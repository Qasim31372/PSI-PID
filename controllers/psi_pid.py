"""Six-Layer PSI-PID Closed-Loop Resource Controller (Python 3.10+ stdlib only).

Executes every 2 seconds (dt = 2.0 s) across co-located Docker containers:
  Layer 1: Kernel telemetry (PSI avg10, memory.*, cpu.stat) + P95 web latency
  Layer 2: Active RSS (Eq. 1), CPU/Memory errors (Eqs. 2-3), 5% deadband (Eq. 4)
  Layer 3: Dual discrete PID loops with [-I_max, +I_max] anti-windup (Eqs. 5-6)
  Layer 4: Throttling-free cpu.weight [50, 5000] + noisy-neighbor suppression (Eq. 7)
  Layer 5: OOM-safe memory.high (0.5x shrink, 1.20*M_rss floor, mem.max ceiling, Eqs. 8-10)
  Layer 6: Direct cgroups v2 writes (< 5 ms) + audit logging + self-overhead tracking
"""

import argparse
import csv
from dataclasses import dataclass, field
import os
import signal
import sys
import time

from controllers.cgroup_utils import (
    AsyncWebMetricsReader,
    ContainerCgroup,
    SelfOverheadTracker,
    fetch_web_metrics,
    read_cpu_stat,
    read_cpu_weight,
    read_host_ram_bytes,
    read_limit_value,
    read_memory_current,
    read_memory_events,
    read_memory_stat_inactive_file,
    read_psi_some_avg10,
    resolve_container_cgroup,
    write_cpu_max,
    write_cpu_weight,
    write_memory_high,
    write_memory_max,
)


def clip(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


@dataclass
class ControllerConfig:
    dt: float = 2.0
    slo_ms: float = 200.0
    p_cpu_target: float = 5.0       # some avg10 (%)
    p_mem_target: float = 2.0       # some avg10 (%)
    rho_target: float = 0.80        # target M_rss / memory.high
    alpha_web: float = 0.50         # blend PSI and P95 latency for web tier
    beta_mem: float = 0.50          # blend mem PSI and M_rss ratio
    deadband: float = 0.05          # Eq. (4): delta_db = 0.05 (5%)

    # CPU PID parameters
    kp_cpu: float = 220.0
    ki_cpu: float = 45.0
    kd_cpu: float = 60.0
    i_max_cpu: float = 4.0
    cpu_weight_min: int = 50
    critical_cpu_weight_min: int = 200
    cpu_weight_max: int = 5000

    # Memory PID parameters (fractional increment scaled by current mem.high)
    kp_mem: float = 0.18
    ki_mem: float = 0.04
    kd_mem: float = 0.05
    i_max_mem: float = 2.0
    mem_safety_floor_mult: float = 1.20
    mem_shrink_damping: float = 0.50
    mem_max_ceiling_mult: float = 1.15
    min_mem_high_bytes: int = 96 * 1024 * 1024
    critical_min_mem_high_bytes: int = 128 * 1024 * 1024
    max_mem_step_up_frac: float = 0.50
    worker_mem_high_frac: float = 0.45

    # Noisy-neighbor suppression step toward 50 when critical app stalls
    worker_suppress_floor: int = 50
    worker_suppress_step: int = 400


@dataclass
class PIDState:
    integral_cpu: float = 0.0
    prev_err_cpu: float = 0.0
    integral_mem: float = 0.0
    prev_err_mem: float = 0.0
    cpu_weight: int = 1000
    cpu_max_us: int | None = None
    mem_high_bytes: int = 512 * 1024 * 1024
    mem_max_bytes: int = 588 * 1024 * 1024


@dataclass
class TelemetrySample:
    name: str
    role: str
    cpu_psi: float
    mem_psi: float
    mem_current: int
    inactive_file: int
    m_rss: int
    nr_throttled: int
    throttled_usec: int
    oom_kill: int
    p95_ms: float


class PSIPIDController:
    """Six-layer PSI-PID feedback controller."""

    def __init__(
        self,
        containers: list[ContainerCgroup],
        host_ram_bytes: int,
        web_metrics_url: str = "http://127.0.0.1:8000/metrics",
        config: ControllerConfig | None = None,
        use_async_metrics: bool = True,
    ) -> None:
        self.containers = containers
        self.host_ram_bytes = host_ram_bytes
        self.web_metrics_url = web_metrics_url
        self.cfg = config or ControllerConfig()
        self.states: dict[str, PIDState] = {}
        self.overhead = SelfOverheadTracker()
        self._metrics_reader = AsyncWebMetricsReader(web_metrics_url) if use_async_metrics else None
        self._init_container_states()

    def close(self) -> None:
        if self._metrics_reader is not None:
            self._metrics_reader.stop()

    def _init_container_states(self) -> None:
        initial_weights = {"web": 1200, "db": 1200, "worker": 200}
        initial_mem_high = {
            "web": min(self.host_ram_bytes // 3, 768 * 1024 * 1024),
            "db": min(self.host_ram_bytes // 3, 768 * 1024 * 1024),
            "worker": min(self.host_ram_bytes // 4, 512 * 1024 * 1024),
        }
        for c in self.containers:
            w = initial_weights.get(c.role, 500)
            role_min_mh = (
                self.cfg.critical_min_mem_high_bytes
                if c.role in ("web", "db")
                else self.cfg.min_mem_high_bytes
            )
            mh = max(role_min_mh, initial_mem_high.get(c.role, 512 * 1024 * 1024))
            mm = min(int(round(self.cfg.mem_max_ceiling_mult * mh)), self.host_ram_bytes)
            # Layer 4: Remove freezing hard --cpus caps across all containers
            write_cpu_max(c.cgroup_dir, None)
            write_cpu_weight(c.cgroup_dir, w)
            write_memory_max(c.cgroup_dir, mm)
            write_memory_high(c.cgroup_dir, mh)

            actual_w = read_cpu_weight(c.cgroup_dir)
            actual_mh = read_limit_value(os.path.join(c.cgroup_dir, "memory.high"), self.host_ram_bytes)
            actual_mm = read_limit_value(os.path.join(c.cgroup_dir, "memory.max"), self.host_ram_bytes)
            self.states[c.name] = PIDState(
                cpu_weight=actual_w,
                mem_high_bytes=actual_mh,
                mem_max_bytes=actual_mm,
            )

    # Layer 1: Kernel Telemetry and Latency Monitoring
    def _layer1_telemetry(self) -> dict[str, TelemetrySample]:
        web_stats = self._metrics_reader.get() if self._metrics_reader is not None else fetch_web_metrics(self.web_metrics_url)
        samples: dict[str, TelemetrySample] = {}
        for c in self.containers:
            cpu_psi = read_psi_some_avg10(os.path.join(c.cgroup_dir, "cpu.pressure"))
            mem_psi = read_psi_some_avg10(os.path.join(c.cgroup_dir, "memory.pressure"))
            mem_cur = read_memory_current(c.cgroup_dir)
            inact = read_memory_stat_inactive_file(c.cgroup_dir)
            cpu_stat = read_cpu_stat(c.cgroup_dir)
            mem_ev = read_memory_events(c.cgroup_dir)
            p95 = web_stats["p95_ms"] if c.role == "web" else 0.0
            samples[c.name] = TelemetrySample(
                name=c.name,
                role=c.role,
                cpu_psi=cpu_psi,
                mem_psi=mem_psi,
                mem_current=mem_cur,
                inactive_file=inact,
                m_rss=max(0, mem_cur - inact),  # Eq. (1)
                nr_throttled=cpu_stat.get("nr_throttled", 0),
                throttled_usec=cpu_stat.get("throttled_usec", 0),
                oom_kill=mem_ev.get("oom_kill", 0),
                p95_ms=p95,
            )
        return samples

    # Layer 2: Signal Filtering and Error Normalization (Eqs. 1-4)
    def _apply_deadband(self, err: float) -> float:
        return 0.0 if abs(err) < self.cfg.deadband else err

    def _layer2_errors(self, s: TelemetrySample, st: PIDState) -> tuple[float, float]:
        has_traffic = s.role == "web" and s.p95_ms > 0.0
        alpha = self.cfg.alpha_web if has_traffic else 1.0
        psi_cpu_term = (s.cpu_psi - self.cfg.p_cpu_target) / self.cfg.p_cpu_target
        lat_term = (s.p95_ms - self.cfg.slo_ms) / self.cfg.slo_ms if has_traffic else 0.0
        raw_e_cpu = alpha * psi_cpu_term + (1.0 - alpha) * lat_term  # Eq. (2)

        psi_mem_term = (s.mem_psi - self.cfg.p_mem_target) / self.cfg.p_mem_target
        rss_ratio = s.m_rss / max(1, st.mem_high_bytes)
        raw_e_mem = self.cfg.beta_mem * psi_mem_term + (1.0 - self.cfg.beta_mem) * (
            rss_ratio - self.cfg.rho_target
        )  # Eq. (3)

        return self._apply_deadband(raw_e_cpu), self._apply_deadband(raw_e_mem)  # Eq. (4)

    # Layer 3: Dual Discrete PID Control Loop (Eqs. 5-6)
    def _layer3_pid(self, e_cpu: float, e_mem: float, st: PIDState, s: TelemetrySample) -> tuple[float, float]:
        dt = self.cfg.dt

        st.integral_cpu = clip(
            st.integral_cpu + e_cpu * dt, -self.cfg.i_max_cpu, self.cfg.i_max_cpu
        )  # Eq. (5)
        d_cpu = (e_cpu - st.prev_err_cpu) / dt
        du_cpu = self.cfg.kp_cpu * e_cpu + self.cfg.ki_cpu * st.integral_cpu + self.cfg.kd_cpu * d_cpu
        st.prev_err_cpu = e_cpu

        # Conditional anti-windup: prevent stale PSI avg10 from compounding mem_high when headroom is already ample
        rss_ratio = s.m_rss / max(1, st.mem_high_bytes)
        if e_mem > 0.0 and rss_ratio < self.cfg.rho_target * 0.80:
            st.integral_mem = max(0.0, st.integral_mem * 0.3)
            eff_e_mem = 0.0
        else:
            st.integral_mem = clip(
                st.integral_mem + e_mem * dt, -self.cfg.i_max_mem, self.cfg.i_max_mem
            )  # Eq. (5)
            eff_e_mem = e_mem
        d_mem = (eff_e_mem - st.prev_err_mem) / dt
        du_mem_frac = self.cfg.kp_mem * eff_e_mem + self.cfg.ki_mem * st.integral_mem + self.cfg.kd_mem * d_mem
        du_mem_frac = clip(du_mem_frac, -1.0, self.cfg.max_mem_step_up_frac)
        st.prev_err_mem = eff_e_mem
        du_mem_bytes = du_mem_frac * st.mem_high_bytes  # Eq. (6)

        return du_cpu, du_mem_bytes

    def step(self, tick: int) -> list[dict]:
        """Execute one complete 6-layer closed-loop cycle and return audit records."""
        t0 = time.perf_counter()

        # Layer 1
        samples = self._layer1_telemetry()

        # Check whether any critical workload (web or db) is experiencing CPU pressure/SLO stress
        critical_stalled = any(
            (s.role in ("web", "db") and (s.cpu_psi > self.cfg.p_cpu_target or s.p95_ms > self.cfg.slo_ms))
            for s in samples.values()
        )

        rows: list[dict] = []
        pending_writes: list[tuple[ContainerCgroup, PIDState, int, int | None, int, int]] = []

        for c in self.containers:
            s = samples[c.name]
            st = self.states[c.name]

            # Layer 2
            e_cpu, e_mem = self._layer2_errors(s, st)

            # Layer 3
            du_cpu, du_mem_bytes = self._layer3_pid(e_cpu, e_mem, st, s)

            # Layer 4: Critical web/db remain 100% throttling-free (cpu.max = max);
            # greedy noisy worker gets suppressed via cpu.weight -> 50 and soft-capped only while critical apps stall.
            new_cpu_max_us: int | None = None
            if c.role == "worker" and critical_stalled:
                new_weight = max(self.cfg.worker_suppress_floor, st.cpu_weight - self.cfg.worker_suppress_step)
                if s.m_rss > 64 * 1024 * 1024 or s.cpu_psi > 12.0:
                    new_cpu_max_us = 25000  # 0.25 core noisy-neighbor containment while SLO stressed
            else:
                w_min = self.cfg.critical_cpu_weight_min if c.role in ("web", "db") else self.cfg.cpu_weight_min
                w_max = 1000 if c.role == "worker" else self.cfg.cpu_weight_max
                new_weight = int(round(clip(st.cpu_weight + du_cpu, w_min, w_max)))

            # Layer 5: OOM-Safe Soft Memory Guard (Eqs. 8-10)
            du_mem_safe = du_mem_bytes if du_mem_bytes >= 0 else self.cfg.mem_shrink_damping * du_mem_bytes  # Eq. (8)
            role_min_mh = (
                self.cfg.critical_min_mem_high_bytes
                if c.role in ("web", "db")
                else self.cfg.min_mem_high_bytes
            )
            floor_bytes = max(role_min_mh, int(round(self.cfg.mem_safety_floor_mult * s.m_rss)))
            role_cap = (
                int(round(self.host_ram_bytes * self.cfg.worker_mem_high_frac))
                if c.role == "worker"
                else self.host_ram_bytes
            )
            # Ensure even a capped worker never has memory.high forced below 1.20 * M_rss unless host RAM exhausted
            effective_cap = min(self.host_ram_bytes, max(role_cap, floor_bytes))
            new_mem_high = min(
                effective_cap,
                max(int(round(st.mem_high_bytes + du_mem_safe)), floor_bytes),
            )  # Eq. (9)
            new_mem_max = min(
                int(round(self.cfg.mem_max_ceiling_mult * new_mem_high)),
                self.host_ram_bytes,
            )  # Eq. (10)

            pending_writes.append((c, st, new_weight, new_cpu_max_us, new_mem_high, new_mem_max))

            rows.append(
                {
                    "timestamp": round(time.time(), 3),
                    "tick": tick,
                    "container": c.name,
                    "role": c.role,
                    "cpu_psi": round(s.cpu_psi, 3),
                    "mem_psi": round(s.mem_psi, 3),
                    "p95_ms": round(s.p95_ms, 3),
                    "m_rss_mb": round(s.m_rss / (1024 * 1024), 3),
                    "mem_current_mb": round(s.mem_current / (1024 * 1024), 3),
                    "e_cpu": round(e_cpu, 4),
                    "e_mem": round(e_mem, 4),
                    "cpu_weight": new_weight,
                    "mem_high_mb": round(new_mem_high / (1024 * 1024), 3),
                    "mem_max_mb": round(new_mem_max / (1024 * 1024), 3),
                    "nr_throttled": s.nr_throttled,
                    "throttled_usec": s.throttled_usec,
                    "oom_kill": s.oom_kill,
                }
            )

        # Layer 6: Direct Cgroup Actuation (safe order: raise memory.max before memory.high when growing)
        for c, st, new_w, new_cmax, new_mh, new_mm in pending_writes:
            if new_cmax != st.cpu_max_us:
                write_cpu_max(c.cgroup_dir, new_cmax)
                st.cpu_max_us = new_cmax
            if new_w != st.cpu_weight:
                write_cpu_weight(c.cgroup_dir, new_w)
                st.cpu_weight = new_w
            if new_mm >= st.mem_max_bytes:
                if new_mm != st.mem_max_bytes:
                    write_memory_max(c.cgroup_dir, new_mm)
                    st.mem_max_bytes = new_mm
                if new_mh != st.mem_high_bytes:
                    write_memory_high(c.cgroup_dir, new_mh)
                    st.mem_high_bytes = new_mh
            else:
                if new_mh != st.mem_high_bytes:
                    write_memory_high(c.cgroup_dir, new_mh)
                    st.mem_high_bytes = new_mh
                if new_mm != st.mem_max_bytes:
                    write_memory_max(c.cgroup_dir, new_mm)
                    st.mem_max_bytes = new_mm

        loop_ms = (time.perf_counter() - t0) * 1000.0
        ctrl_cpu_pct, ctrl_rss_mb = self.overhead.sample()
        for r in rows:
            r["loop_ms"] = round(loop_ms, 3)
            r["ctrl_cpu_pct"] = ctrl_cpu_pct
            r["ctrl_rss_mb"] = ctrl_rss_mb

        return rows


CSV_COLUMNS = [
    "timestamp", "tick", "container", "role",
    "cpu_psi", "mem_psi", "p95_ms", "m_rss_mb", "mem_current_mb",
    "e_cpu", "e_mem", "cpu_weight", "mem_high_mb", "mem_max_mb",
    "nr_throttled", "throttled_usec", "oom_kill",
    "loop_ms", "ctrl_cpu_pct", "ctrl_rss_mb",
]


def run_loop(
    duration_sec: int,
    log_csv: str,
    web_name: str = "psi_pid_web",
    db_name: str = "psi_pid_db",
    worker_name: str = "psi_pid_worker",
    web_url: str = "http://127.0.0.1:8000/metrics",
) -> None:
    containers = [
        resolve_container_cgroup(web_name, "web"),
        resolve_container_cgroup(db_name, "db"),
        resolve_container_cgroup(worker_name, "worker"),
    ]
    ctrl = PSIPIDController(
        containers=containers,
        host_ram_bytes=read_host_ram_bytes(),
        web_metrics_url=web_url,
    )

    os.makedirs(os.path.dirname(os.path.abspath(log_csv)), exist_ok=True)
    stop_flag = False

    def _handle_sig(_signum, _frame) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    end_time = time.monotonic() + duration_sec if duration_sec > 0 else float("inf")
    tick = 0

    try:
        with open(log_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            while not stop_flag and time.monotonic() < end_time:
                tick_start = time.monotonic()
                rows = ctrl.step(tick)
                writer.writerows(rows)
                f.flush()
                tick += 1
                sleep_for = max(0.0, ctrl.cfg.dt - (time.monotonic() - tick_start))
                if sleep_for > 0:
                    time.sleep(sleep_for)
    finally:
        ctrl.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 6-layer PSI-PID cgroups v2 controller")
    parser.add_argument("--duration", type=int, default=0, help="Run seconds (0 = until SIGTERM)")
    parser.add_argument("--log-csv", type=str, default="results/psi_pid_trace.csv")
    parser.add_argument("--web-container", type=str, default="psi_pid_web")
    parser.add_argument("--db-container", type=str, default="psi_pid_db")
    parser.add_argument("--worker-container", type=str, default="psi_pid_worker")
    parser.add_argument("--web-metrics-url", type=str, default="http://127.0.0.1:8000/metrics")
    args = parser.parse_args()
    run_loop(
        duration_sec=args.duration,
        log_csv=args.log_csv,
        web_name=args.web_container,
        db_name=args.db_container,
        worker_name=args.worker_container,
        web_url=args.web_metrics_url,
    )


if __name__ == "__main__":
    main()
