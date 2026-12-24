"""Unit and mock-sysfs verification tests for PSI-PID, baselines, and analyzer."""

import csv
import json
import os
import tempfile
import unittest
from unittest import mock

from benchmark.analyze_results import analyze_all
from controllers.base_runner import HardLimitState
from controllers.cgroup_utils import ContainerCgroup
from controllers.hard_pid import hard_pid_step
from controllers.psi_pid import ControllerConfig, PSIPIDController
from controllers.threshold_hard import threshold_step


def _create_mock_cgroup_dir(base: str, name: str) -> str:
    d = os.path.join(base, name)
    os.makedirs(d, exist_ok=True)
    files = {
        "cpu.pressure": "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
        "memory.pressure": "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
        "memory.current": str(200 * 1024 * 1024) + "\n",
        "memory.stat": f"inactive_file {80 * 1024 * 1024}\n",
        "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n",
        "cpu.stat": "usage_usec 1000000\nnr_periods 10\nnr_throttled 0\nthrottled_usec 0\n",
        "cpu.weight": "100\n",
        "cpu.max": "max 100000\n",
        "memory.high": str(512 * 1024 * 1024) + "\n",
        "memory.max": str(600 * 1024 * 1024) + "\n",
    }
    for fname, content in files.items():
        with open(os.path.join(d, fname), "w", encoding="utf-8") as f:
            f.write(content)
    return d


class TestPSIPIDController(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.host_ram = 8 * 1024 * 1024 * 1024
        self.web_dir = _create_mock_cgroup_dir(self.tmp.name, "web")
        self.db_dir = _create_mock_cgroup_dir(self.tmp.name, "db")
        self.worker_dir = _create_mock_cgroup_dir(self.tmp.name, "worker")
        self.containers = [
            ContainerCgroup("psi_pid_web", "web", "cid_web", 101, self.web_dir),
            ContainerCgroup("psi_pid_db", "db", "cid_db", 102, self.db_dir),
            ContainerCgroup("psi_pid_worker", "worker", "cid_worker", 103, self.worker_dir),
        ]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @mock.patch("controllers.psi_pid.fetch_web_metrics")
    def test_deadband_suppresses_small_ripples(self, mock_web) -> None:
        # Web P95 = 201 ms (+0.5% error), PSI = 5.1% (+2% error) -> combined < 0.05 deadband
        mock_web.return_value = {"avg_ms": 90.0, "p95_ms": 201.0, "p99_ms": 220.0, "slo_break_pct": 1.0}
        with open(os.path.join(self.web_dir, "cpu.pressure"), "w", encoding="utf-8") as f:
            f.write("some avg10=5.10 avg60=0.00 avg300=0.00 total=0\n")

        ctrl = PSIPIDController(self.containers, self.host_ram, config=ControllerConfig(), use_async_metrics=False)
        ctrl.step(0)  # warm up file cache / AV scan on temp NTFS
        rows = ctrl.step(1)
        web_row = next(r for r in rows if r["role"] == "web")
        self.assertEqual(web_row["e_cpu"], 0.0)
        self.assertLess(web_row["loop_ms"], 10.0)

    @mock.patch("controllers.psi_pid.fetch_web_metrics")
    def test_noisy_neighbor_suppression_and_zero_hard_throttling(self, mock_web) -> None:
        mock_web.return_value = {"avg_ms": 140.0, "p95_ms": 340.0, "p99_ms": 420.0, "slo_break_pct": 25.0}
        with open(os.path.join(self.web_dir, "cpu.pressure"), "w", encoding="utf-8") as f:
            f.write("some avg10=28.00 avg60=0.00 avg300=0.00 total=0\n")

        ctrl = PSIPIDController(self.containers, self.host_ram, use_async_metrics=False)
        init_worker_w = ctrl.states["psi_pid_worker"].cpu_weight
        rows = ctrl.step(0)
        worker_row = next(r for r in rows if r["role"] == "worker")
        web_row = next(r for r in rows if r["role"] == "web")

        self.assertLess(worker_row["cpu_weight"], init_worker_w)
        self.assertGreaterEqual(worker_row["cpu_weight"], 50)
        self.assertGreater(web_row["cpu_weight"], 1200)
        # Critical containers must remain unthrottled (cpu.max == max)
        with open(os.path.join(self.web_dir, "cpu.max"), "r", encoding="utf-8") as f:
            self.assertTrue(f.read().startswith("max "))

    @mock.patch("controllers.psi_pid.fetch_web_metrics")
    def test_oom_safety_floor_asymmetric_shrink_and_ceiling(self, mock_web) -> None:
        mock_web.return_value = {"avg_ms": 40.0, "p95_ms": 80.0, "p99_ms": 100.0, "slo_break_pct": 0.0}
        # DB active M_rss = 400 MB - 100 MB = 300 MB -> 1.20 * M_rss = 360 MB floor
        with open(os.path.join(self.db_dir, "memory.current"), "w", encoding="utf-8") as f:
            f.write(str(400 * 1024 * 1024) + "\n")
        with open(os.path.join(self.db_dir, "memory.stat"), "w", encoding="utf-8") as f:
            f.write(f"inactive_file {100 * 1024 * 1024}\n")

        ctrl = PSIPIDController(self.containers, self.host_ram, use_async_metrics=False)
        # Run 5 idle shrink cycles; DB memory.high must never fall below 1.20 * 300 MB = 360 MB
        for t in range(5):
            ctrl.step(t)
        db_st = ctrl.states["psi_pid_db"]
        self.assertGreaterEqual(db_st.mem_high_bytes, 360 * 1024 * 1024)
        self.assertLessEqual(db_st.mem_max_bytes, self.host_ram)
        self.assertAlmostEqual(
            db_st.mem_max_bytes / db_st.mem_high_bytes, 1.15, places=2
        )


class TestBaselinesAndAnalyzer(unittest.TestCase):
    def test_threshold_and_hard_pid_steps(self) -> None:
        c = ContainerCgroup("w", "web", "id", 1, "/tmp")
        st = HardLimitState(quota_cores=1.0, mem_max_bytes=512 * 1024 * 1024)
        q_up, m_up = threshold_step(c, st, cpu_util=0.95, mem_util=0.92, _dt=2.0)
        self.assertGreater(q_up, 1.0)
        self.assertGreater(m_up, st.mem_max_bytes)

        q_pid, m_pid = hard_pid_step(c, st, cpu_util=0.95, mem_util=0.95, dt=2.0)
        self.assertGreater(q_pid, 1.0)
        self.assertGreater(m_pid, st.mem_max_bytes)

    def test_analyzer_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for method, p95, throttled in [("static", 310.0, 42), ("psi_pid", 145.0, 0)]:
                tdir = os.path.join(tmp, method, "burst", "trial_1")
                os.makedirs(tdir, exist_ok=True)
                with open(os.path.join(tdir, "controller_trace.csv"), "w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow([
                        "timestamp", "tick", "container", "role", "cpu_psi", "mem_psi",
                        "p95_ms", "m_rss_mb", "mem_current_mb", "e_cpu", "e_mem",
                        "cpu_weight", "mem_high_mb", "mem_max_mb", "nr_throttled",
                        "throttled_usec", "oom_kill", "loop_ms", "ctrl_cpu_pct", "ctrl_rss_mb",
                    ])
                    for tick, val in enumerate([120.0, p95, 160.0, 150.0, 140.0]):
                        w.writerow([
                            1000 + tick * 2, tick, "psi_pid_web", "web", 2.0, 0.5,
                            val, 150.0, 200.0, 0.0, 0.0, 1200, 400.0 if method == "psi_pid" else 768.0,
                            768.0, throttled if tick == 4 else 0, throttled * 1000, 0, 1.2, 0.3, 18.0,
                        ])
                with open(os.path.join(tdir, "locust_stats.csv"), "w", newline="", encoding="utf-8") as f:
                    w = csv.writer(f)
                    w.writerow(["Type", "Name", "Average Response Time", "95%", "99%"])
                    w.writerow(["GET", "/work", 80.0, p95, p99 := p95 + 40.0])
                    w.writerow(["", "Aggregated", 80.0, p95, p99])
                with open(os.path.join(tdir, "safety_summary.json"), "w", encoding="utf-8") as f:
                    json.dump({"psi_pid_web": {"restart_count": 0, "oom_killed": False}}, f)

            out_dir = os.path.join(tmp, "summary")
            analyze_all(tmp, out_dir)
            self.assertTrue(os.path.exists(os.path.join(out_dir, "summary_metrics.csv")))
            self.assertTrue(os.path.exists(os.path.join(out_dir, "comparison_table.md")))


if __name__ == "__main__":
    unittest.main()
