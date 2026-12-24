"""Baseline 3: Hard-Limit Threshold Scaling (70%/90% utilization rules)."""

import argparse
from controllers.base_runner import HardLimitState, run_hard_baseline_loop
from controllers.cgroup_utils import ContainerCgroup, read_host_cpu_count, read_host_ram_bytes

HOST_CPUS = float(read_host_cpu_count())
HOST_RAM = read_host_ram_bytes()
MIN_CORES = 0.25
MIN_MEM = 96 * 1024 * 1024


def threshold_step(
    _c: ContainerCgroup,
    st: HardLimitState,
    cpu_util: float,
    mem_util: float,
    _dt: float,
) -> tuple[float, int]:
    q = st.quota_cores
    if cpu_util >= 0.90:
        q = min(HOST_CPUS, q * 1.25)
    elif cpu_util <= 0.70:
        q = max(MIN_CORES, q * 0.85)

    m = st.mem_max_bytes
    if mem_util >= 0.90:
        m = min(HOST_RAM, int(round(m * 1.25)))
    elif mem_util <= 0.70:
        m = max(MIN_MEM, int(round(m * 0.85)))

    return q, m


def main() -> None:
    p = argparse.ArgumentParser(description="Baseline 3: Hard-Limit Threshold 70%/90%")
    p.add_argument("--duration", type=int, default=0)
    p.add_argument("--log-csv", type=str, default="results/threshold_hard_trace.csv")
    args = p.parse_args()
    run_hard_baseline_loop(duration_sec=args.duration, log_csv=args.log_csv, step_fn=threshold_step)


if __name__ == "__main__":
    main()
