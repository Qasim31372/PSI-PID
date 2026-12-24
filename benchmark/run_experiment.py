"""Automated 3-trial experiment orchestrator for PSI-PID and Docker baselines."""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

from controllers.cgroup_utils import inspect_docker_safety, read_host_ram_bytes

METHOD_MODULES = {
    "psi_pid": "controllers.psi_pid",
    "static": "controllers.static_limits",
    "threshold_hard": "controllers.threshold_hard",
    "hard_pid": "controllers.hard_pid",
}

CONTAINERS = ["psi_pid_web", "psi_pid_db", "psi_pid_worker"]


def _post_json(url: str, payload: dict) -> None:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()


def _wait_ready(url: str, timeout_s: int = 60) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(1.0)
    raise RuntimeError(f"Service did not become healthy within {timeout_s}s: {url}")


def _reset_testbed(root_dir: str) -> None:
    """Recreate containers cleanly so RestartCount, OOMKilled, and cpu.stat reset to zero."""
    subprocess.run(["docker", "compose", "down"], cwd=root_dir, check=True)
    subprocess.run(["docker", "compose", "up", "-d"], cwd=root_dir, check=True)
    _wait_ready("http://127.0.0.1:8000/health", timeout_s=90)
    _wait_ready("http://127.0.0.1:8001/", timeout_s=30)


def _compute_stress_mb(profile: str = "standard") -> int:
    """Choose intense but safe stress-ng VM allocation proportional to host RAM."""
    host_mb = read_host_ram_bytes() // (1024 * 1024)
    if profile == "heavy":
        # Push worker >2x its 512 MB static limit (~1.1 GB total across 2 vm workers on 4 GB VM)
        return max(384, min(1200, (host_mb * 14) // 100))
    # Two vm workers: ~25% host RAM total to trigger real memory pressure without host freeze
    per_worker_mb = max(256, min(1024, host_mb // 8))
    return per_worker_mb


def run_single_trial(
    root_dir: str,
    method: str,
    scenario: str,
    trial: int,
    smoke: bool,
    profile: str = "standard",
    results_subdir: str = "results",
) -> None:
    out_dir = os.path.join(root_dir, results_subdir, method, scenario, f"trial_{trial}")
    os.makedirs(out_dir, exist_ok=True)
    print(f"\n=== Running method={method} scenario={scenario} trial={trial} profile={profile} ===")

    _reset_testbed(root_dir)
    trace_csv = os.path.join(out_dir, "controller_trace.csv")
    ctrl_cmd = [
        sys.executable, "-m", METHOD_MODULES[method],
        "--log-csv", trace_csv,
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = root_dir + (os.pathsep + env["PYTHONPATH"] if "PYTHONPATH" in env else "")

    ctrl_proc = subprocess.Popen(ctrl_cmd, cwd=root_dir, env=env)
    time.sleep(6.0 if profile == "heavy" else 4.0)

    stress_active = False
    try:
        if scenario == "noisy":
            vm_mb = _compute_stress_mb(profile)
            timeout_s = 120 if smoke else (160 if profile == "heavy" else 280)
            cpu_w = 6 if profile == "heavy" else 4
            _post_json(
                "http://127.0.0.1:8001/start",
                {"cpu": cpu_w, "vm": 2, "vm_bytes": f"{vm_mb}M", "timeout": timeout_s},
            )
            stress_active = True

        locust_env = env.copy()
        locust_env["SCENARIO"] = scenario
        locust_env["FAST_SMOKE"] = "1" if smoke else "0"
        locust_env["LOAD_PROFILE"] = profile
        locust_prefix = os.path.join(out_dir, "locust")
        locust_cmd = [
            "locust",
            "-f", os.path.join(root_dir, "load", "locustfile.py"),
            "--host", "http://127.0.0.1:8000",
            "--headless",
            "--csv", locust_prefix,
            "--csv-full-history",
            "--exit-code-on-error", "0",
        ]
        subprocess.run(locust_cmd, cwd=root_dir, env=locust_env, check=False)
    finally:
        if stress_active:
            try:
                _post_json("http://127.0.0.1:8001/stop", {})
            except Exception:
                pass
        ctrl_proc.terminate()
        try:
            ctrl_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            ctrl_proc.kill()

    safety = {c: inspect_docker_safety(c) for c in CONTAINERS}
    with open(os.path.join(out_dir, "safety_summary.json"), "w", encoding="utf-8") as f:
        json.dump(safety, f, indent=2)
    # Fix ownership when executed with sudo so non-root analysis scripts can write results/summary
    sudo_uid = os.environ.get("SUDO_UID")
    sudo_gid = os.environ.get("SUDO_GID")
    if sudo_uid and sudo_gid:
        uid, gid = int(sudo_uid), int(sudo_gid)
        results_root = os.path.join(root_dir, results_subdir)
        for dp, _, fns in os.walk(results_root):
            os.chown(dp, uid, gid)
            for fn in fns:
                os.chown(os.path.join(dp, fn), uid, gid)
    print("Saved trial outputs to:", out_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run PSI-PID & baseline container benchmarks")
    parser.add_argument(
        "--methods",
        nargs="+",
        default=["psi_pid", "static", "threshold_hard", "hard_pid"],
        choices=list(METHOD_MODULES.keys()),
    )
    parser.add_argument(
        "--scenarios",
        nargs="+",
        default=["ramp", "burst", "noisy"],
        choices=["ramp", "burst", "noisy"],
    )
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--smoke", action="store_true", help="Compressed ~90s validation runs")
    parser.add_argument(
        "--profile",
        choices=["standard", "heavy"],
        default="standard",
        help="standard = Section V defaults; heavy = upper-limit saturation profile",
    )
    parser.add_argument("--results-dir", type=str, default="results")
    args = parser.parse_args()

    profile = "smoke" if args.smoke else args.profile
    root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for method in args.methods:
        for scenario in args.scenarios:
            for trial in range(1, args.trials + 1):
                run_single_trial(
                    root_dir,
                    method,
                    scenario,
                    trial,
                    args.smoke,
                    profile=profile,
                    results_subdir=args.results_dir,
                )


if __name__ == "__main__":
    main()
