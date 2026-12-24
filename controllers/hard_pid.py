"""Baseline 4: Hard-Limit PID Controller (2s PID actuating cpu.max & memory.max).

Uses identical discrete PID structure without Linux PSI, cpu.weight, or memory.high,
isolating the impact of PSI sensing and throttling-free soft resource control.
"""

import argparse
from controllers.base_runner import HardLimitState, run_hard_baseline_loop
from controllers.cgroup_utils import ContainerCgroup, read_host_cpu_count, read_host_ram_bytes

HOST_CPUS = float(read_host_cpu_count())
HOST_RAM = read_host_ram_bytes()
MIN_CORES = 0.25
MIN_MEM = 96 * 1024 * 1024

TARGET_CPU_UTIL = 0.75
TARGET_MEM_UTIL = 0.80
KP_CPU, KI_CPU, KD_CPU = 0.80, 0.15, 0.20
KP_MEM, KI_MEM, KD_MEM = 0.25, 0.05, 0.08
I_MAX = 2.0


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def hard_pid_step(
    _c: ContainerCgroup,
    st: HardLimitState,
    cpu_util: float,
    mem_util: float,
    dt: float,
) -> tuple[float, int]:
    e_cpu = cpu_util - TARGET_CPU_UTIL
    st.integral_cpu = _clip(st.integral_cpu + e_cpu * dt, -I_MAX, I_MAX)
    d_cpu = (e_cpu - st.prev_err_cpu) / dt
    du_cpu = KP_CPU * e_cpu + KI_CPU * st.integral_cpu + KD_CPU * d_cpu
    st.prev_err_cpu = e_cpu
    new_q = _clip(st.quota_cores + du_cpu, MIN_CORES, HOST_CPUS)

    e_mem = mem_util - TARGET_MEM_UTIL
    st.integral_mem = _clip(st.integral_mem + e_mem * dt, -I_MAX, I_MAX)
    d_mem = (e_mem - st.prev_err_mem) / dt
    du_mem_frac = KP_MEM * e_mem + KI_MEM * st.integral_mem + KD_MEM * d_mem
    st.prev_err_mem = e_mem
    new_m = int(_clip(round(st.mem_max_bytes * (1.0 + du_mem_frac)), MIN_MEM, HOST_RAM))

    return new_q, new_m


def main() -> None:
    p = argparse.ArgumentParser(description="Baseline 4: Hard-Limit PID Controller")
    p.add_argument("--duration", type=int, default=0)
    p.add_argument("--log-csv", type=str, default="results/hard_pid_trace.csv")
    args = p.parse_args()
    run_hard_baseline_loop(duration_sec=args.duration, log_csv=args.log_csv, step_fn=hard_pid_step)


if __name__ == "__main__":
    main()
