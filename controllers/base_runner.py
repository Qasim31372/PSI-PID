"""Shared telemetry, logging, and control-loop harness for baseline controllers."""

import csv
from dataclasses import dataclass
import os
import signal
import time
from typing import Callable

from controllers.cgroup_utils import (
    AsyncWebMetricsReader,
    ContainerCgroup,
    SelfOverheadTracker,
    read_cpu_stat,
    read_cpu_weight,
    read_host_cpu_count,
    read_host_ram_bytes,
    read_limit_value,
    read_memory_current,
    read_memory_events,
    read_memory_stat_inactive_file,
    read_psi_some_avg10,
    resolve_container_cgroup,
    write_cpu_max,
    write_cpu_weight,
    write_memory_max,
)

BASELINE_CSV_COLUMNS = [
    "timestamp", "tick", "container", "role",
    "cpu_psi", "mem_psi", "p95_ms", "m_rss_mb", "mem_current_mb",
    "cpu_util_pct", "mem_util_pct", "cpu_quota_cores", "cpu_weight",
    "mem_high_mb", "mem_max_mb", "nr_throttled", "throttled_usec",
    "oom_kill", "loop_ms", "ctrl_cpu_pct", "ctrl_rss_mb",
]


@dataclass
class HardLimitState:
    quota_cores: float
    mem_max_bytes: int
    prev_usage_usec: int = 0
    integral_cpu: float = 0.0
    prev_err_cpu: float = 0.0
    integral_mem: float = 0.0
    prev_err_mem: float = 0.0


def _reset_soft_limits(cgroup_dir: str) -> None:
    """Clear cgroup v2 soft limits so baselines reflect hard-limit behavior."""
    mh = os.path.join(cgroup_dir, "memory.high")
    if os.path.exists(mh):
        with open(mh, "w", encoding="utf-8") as f:
            f.write("max\n")
    write_cpu_weight(cgroup_dir, 100)


def apply_hard_limits(cgroup_dir: str, quota_cores: float, mem_bytes: int) -> None:
    period_us = 100000
    quota_us = max(10000, int(round(quota_cores * period_us)))
    write_cpu_max(cgroup_dir, quota_us, period_us=period_us)
    write_memory_max(cgroup_dir, mem_bytes)


def run_hard_baseline_loop(
    duration_sec: int,
    log_csv: str,
    step_fn: Callable[[ContainerCgroup, HardLimitState, float, float, float], tuple[float, int]],
    web_name: str = "psi_pid_web",
    db_name: str = "psi_pid_db",
    worker_name: str = "psi_pid_worker",
    web_url: str = "http://127.0.0.1:8000/metrics",
    dt: float = 2.0,
) -> None:
    """Run a 2-second baseline controller loop with standardized telemetry logging."""
    host_ram = read_host_ram_bytes()
    host_cpus = read_host_cpu_count()
    containers = [
        resolve_container_cgroup(web_name, "web"),
        resolve_container_cgroup(db_name, "db"),
        resolve_container_cgroup(worker_name, "worker"),
    ]

    # Initial fair hard allocations scaled cleanly to host capacity
    scale_cpu = max(0.5, host_cpus / 4.0)
    init_cores = {
        "web": min(float(host_cpus), 1.5 * scale_cpu),
        "db": min(float(host_cpus), 1.5 * scale_cpu),
        "worker": min(float(host_cpus), 1.0 * scale_cpu),
    }
    init_mem = {
        "web": min(host_ram // 3, 768 * 1024 * 1024),
        "db": min(host_ram // 3, 768 * 1024 * 1024),
        "worker": min(host_ram // 4, 512 * 1024 * 1024),
    }

    states: dict[str, HardLimitState] = {}
    for c in containers:
        _reset_soft_limits(c.cgroup_dir)
        q = init_cores[c.role]
        m = max(128 * 1024 * 1024, init_mem[c.role])
        apply_hard_limits(c.cgroup_dir, q, m)
        cpu_stat = read_cpu_stat(c.cgroup_dir)
        states[c.name] = HardLimitState(
            quota_cores=q,
            mem_max_bytes=m,
            prev_usage_usec=cpu_stat.get("usage_usec", 0),
        )

    overhead = SelfOverheadTracker()
    os.makedirs(os.path.dirname(os.path.abspath(log_csv)), exist_ok=True)
    stop_flag = False

    def _sig(_s, _f) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    end_time = time.monotonic() + duration_sec if duration_sec > 0 else float("inf")
    tick = 0
    metrics_reader = AsyncWebMetricsReader(web_url)

    try:
        with open(log_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=BASELINE_CSV_COLUMNS)
            writer.writeheader()

            while not stop_flag and time.monotonic() < end_time:
                t_start = time.monotonic()
                t0 = time.perf_counter()
                web_stats = metrics_reader.get()
                rows = []

                for c in containers:
                    st = states[c.name]
                    cpu_stat = read_cpu_stat(c.cgroup_dir)
                    usage_now = cpu_stat.get("usage_usec", 0)
                    d_usage = max(0, usage_now - st.prev_usage_usec)
                    st.prev_usage_usec = usage_now

                    # CPU utilization relative to allocated hard quota
                    cpu_util = d_usage / (dt * 1_000_000.0 * max(0.1, st.quota_cores))
                    mem_cur = read_memory_current(c.cgroup_dir)
                    inact = read_memory_stat_inactive_file(c.cgroup_dir)
                    m_rss = max(0, mem_cur - inact)
                    mem_util = mem_cur / max(1, st.mem_max_bytes)

                    new_q, new_m = step_fn(c, st, cpu_util, mem_util, dt)
                    if abs(new_q - st.quota_cores) > 1e-3 or new_m != st.mem_max_bytes:
                        apply_hard_limits(c.cgroup_dir, new_q, new_m)
                        st.quota_cores = new_q
                        st.mem_max_bytes = new_m

                    cpu_psi = read_psi_some_avg10(os.path.join(c.cgroup_dir, "cpu.pressure"))
                    mem_psi = read_psi_some_avg10(os.path.join(c.cgroup_dir, "memory.pressure"))
                    mem_ev = read_memory_events(c.cgroup_dir)
                    mem_high_val = read_limit_value(os.path.join(c.cgroup_dir, "memory.high"), host_ram)

                    rows.append(
                        {
                            "timestamp": round(time.time(), 3),
                            "tick": tick,
                            "container": c.name,
                            "role": c.role,
                            "cpu_psi": round(cpu_psi, 3),
                            "mem_psi": round(mem_psi, 3),
                            "p95_ms": round(web_stats["p95_ms"] if c.role == "web" else 0.0, 3),
                            "m_rss_mb": round(m_rss / (1024 * 1024), 3),
                            "mem_current_mb": round(mem_cur / (1024 * 1024), 3),
                            "cpu_util_pct": round(cpu_util * 100.0, 2),
                            "mem_util_pct": round(mem_util * 100.0, 2),
                            "cpu_quota_cores": round(st.quota_cores, 3),
                            "cpu_weight": read_cpu_weight(c.cgroup_dir),
                            "mem_high_mb": round(mem_high_val / (1024 * 1024), 3),
                            "mem_max_mb": round(st.mem_max_bytes / (1024 * 1024), 3),
                            "nr_throttled": cpu_stat.get("nr_throttled", 0),
                            "throttled_usec": cpu_stat.get("throttled_usec", 0),
                            "oom_kill": mem_ev.get("oom_kill", 0),
                        }
                    )

                loop_ms = (time.perf_counter() - t0) * 1000.0
                ctrl_cpu_pct, ctrl_rss_mb = overhead.sample()
                for r in rows:
                    r["loop_ms"] = round(loop_ms, 3)
                    r["ctrl_cpu_pct"] = ctrl_cpu_pct
                    r["ctrl_rss_mb"] = ctrl_rss_mb

                writer.writerows(rows)
                f.flush()
                tick += 1
                sleep_for = max(0.0, dt - (time.monotonic() - t_start))
                if sleep_for > 0:
                    time.sleep(sleep_for)
    finally:
        metrics_reader.stop()
