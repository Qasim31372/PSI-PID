"""Baseline 1: Static Docker Limits (fixed --cpus and --memory, zero adaptation)."""

import argparse
from controllers.base_runner import HardLimitState, run_hard_baseline_loop
from controllers.cgroup_utils import ContainerCgroup


def static_step(
    _c: ContainerCgroup,
    st: HardLimitState,
    _cpu_util: float,
    _mem_util: float,
    _dt: float,
) -> tuple[float, int]:
    return st.quota_cores, st.mem_max_bytes


def main() -> None:
    p = argparse.ArgumentParser(description="Baseline 1: Static Docker Limits")
    p.add_argument("--duration", type=int, default=0)
    p.add_argument("--log-csv", type=str, default="results/static_trace.csv")
    args = p.parse_args()
    run_hard_baseline_loop(duration_sec=args.duration, log_csv=args.log_csv, step_fn=static_step)


if __name__ == "__main__":
    main()
