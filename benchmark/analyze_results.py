"""Aggregate all 5 performance/safety metric groups and controller overhead across 3 trials."""

import argparse
import csv
import glob
import json
import math
import os
import statistics
from typing import Any


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _mean_std(vals: list[float]) -> tuple[float, float]:
    if not vals:
        return 0.0, 0.0
    if len(vals) == 1:
        return vals[0], 0.0
    return statistics.mean(vals), statistics.stdev(vals)


def _count_bounces(series: list[float], min_delta: float) -> int:
    """Count direction reversals exceeding min_delta (oscillation bounce count)."""
    bounces = 0
    prev_dir = 0
    for a, b in zip(series, series[1:]):
        diff = b - a
        if abs(diff) < min_delta:
            continue
        cur_dir = 1 if diff > 0 else -1
        if prev_dir != 0 and cur_dir != prev_dir:
            bounces += 1
        prev_dir = cur_dir
    return bounces


def _settling_time_sec(web_rows: list[dict], slo_ms: float = 200.0, dt: float = 2.0) -> float:
    """Measure post-violation settling duration until 3 consecutive ticks stay <= SLO."""
    first_bad_idx = None
    for i, r in enumerate(web_rows):
        if _safe_float(r.get("p95_ms")) > slo_ms:
            first_bad_idx = i
            break
    if first_bad_idx is None:
        return 0.0

    consec_good = 0
    for j in range(first_bad_idx + 1, len(web_rows)):
        if _safe_float(web_rows[j].get("p95_ms")) <= slo_ms:
            consec_good += 1
            if consec_good >= 3:
                return round((j - 2 - first_bad_idx) * dt, 2)
        else:
            consec_good = 0
    return round((len(web_rows) - 1 - first_bad_idx) * dt, 2)


def analyze_trial(trial_dir: str) -> dict[str, float]:
    trace_path = os.path.join(trial_dir, "controller_trace.csv")
    stats_path = os.path.join(trial_dir, "locust_stats.csv")
    hist_path = os.path.join(trial_dir, "locust_stats_history.csv")
    safety_path = os.path.join(trial_dir, "safety_summary.json")

    rows: list[dict] = []
    if os.path.exists(trace_path):
        with open(trace_path, "r", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))

    web_rows = [r for r in rows if r.get("role") == "web"]
    all_oom_events = 0
    total_nr_throttled = 0
    crit_nr_throttled = 0
    total_throttled_usec = 0
    by_container: dict[str, list[dict]] = {}
    for r in rows:
        by_container.setdefault(r["container"], []).append(r)

    for c_rows in by_container.values():
        last = c_rows[-1]
        first = c_rows[0]
        all_oom_events += max(0, int(_safe_float(last.get("oom_kill"))))
        d_throt = max(
            0,
            int(_safe_float(last.get("nr_throttled"))) - int(_safe_float(first.get("nr_throttled"))),
        )
        total_nr_throttled += d_throt
        if last.get("role") in ("web", "db"):
            crit_nr_throttled += d_throt
        total_throttled_usec += max(
            0,
            int(_safe_float(last.get("throttled_usec"))) - int(_safe_float(first.get("throttled_usec"))),
        )

    docker_restarts = 0
    docker_oom_killed = 0
    if os.path.exists(safety_path):
        with open(safety_path, "r", encoding="utf-8") as f:
            safety = json.load(f)
        for info in safety.values():
            docker_restarts += int(info.get("restart_count", 0))
            docker_oom_killed += 1 if info.get("oom_killed") else 0

    k3s_pods_path = os.path.join(trial_dir, "pods_end.json")
    if os.path.exists(k3s_pods_path):
        with open(k3s_pods_path, "r", encoding="utf-8") as f:
            pods = json.load(f).get("items", [])
        for pod in pods:
            for cs in pod.get("status", {}).get("containerStatuses", []):
                docker_restarts += int(cs.get("restartCount", 0))
                last_term = cs.get("lastState", {}).get("terminated", {})
                if last_term.get("reason") == "OOMKilled":
                    docker_oom_killed += 1

    # Latency, throughput & failure rate from Locust
    avg_ms = p95_ms = p99_ms = slo_break_pct = fail_pct = rps = 0.0
    if os.path.exists(stats_path):
        with open(stats_path, "r", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("Name") in ("Aggregated", "/work"):
                    avg_ms = _safe_float(r.get("Average Response Time"))
                    p95_ms = _safe_float(r.get("95%"))
                    p99_ms = _safe_float(r.get("99%"))
                    req_cnt = _safe_float(r.get("Request Count"))
                    fail_cnt = _safe_float(r.get("Failure Count"))
                    fail_pct = (fail_cnt / req_cnt) * 100.0 if req_cnt > 0 else 0.0
                    rps = _safe_float(r.get("Requests/s"))
                    if r.get("Name") == "Aggregated":
                        break

    if os.path.exists(hist_path):
        with open(hist_path, "r", encoding="utf-8") as f:
            hist = [r for r in csv.DictReader(f) if r.get("Name") == "Aggregated"]
        if hist:
            breaks = sum(1 for r in hist if _safe_float(r.get("95%")) > 200.0)
            slo_break_pct = (breaks / len(hist)) * 100.0
    elif web_rows:
        breaks = sum(1 for r in web_rows if _safe_float(r.get("p95_ms")) > 200.0)
        slo_break_pct = (breaks / len(web_rows)) * 100.0

    # Effective memory reservation per container sample: min(memory.high, memory.max)
    avg_mem_alloc_mb = statistics.mean(
        [
            min(
                _safe_float(r.get("mem_high_mb"), default=1e9) or 1e9,
                _safe_float(r.get("mem_max_mb"), default=1e9) or 1e9,
            )
            for r in rows
        ]
    ) if rows else 0.0
    if rows and "cpu_quota_cores" in rows[0]:
        avg_cpu_alloc_cores = statistics.mean([_safe_float(r.get("cpu_quota_cores")) for r in rows])
    elif rows:
        # Under proportional cpu.weight, compute effective share fraction vs total weight across containers
        by_tick: dict[str, list[dict]] = {}
        for r in rows:
            by_tick.setdefault(r["tick"], []).append(r)
        shares = []
        for t_rows in by_tick.values():
            tot_w = sum(_safe_float(x.get("cpu_weight")) for x in t_rows) or 1.0
            worker_w = sum(_safe_float(x.get("cpu_weight")) for x in t_rows if x.get("role") == "worker")
            shares.append((tot_w - worker_w) / tot_w)
        avg_cpu_alloc_cores = statistics.mean(shares) if shares else 0.0
    else:
        avg_cpu_alloc_cores = 0.0

    # Bounce count on web actuator (cpu_weight or cpu_quota_cores)
    if web_rows and "cpu_quota_cores" in web_rows[0]:
        bounces = _count_bounces([_safe_float(r["cpu_quota_cores"]) for r in web_rows], min_delta=0.05)
    else:
        bounces = _count_bounces([_safe_float(r["cpu_weight"]) for r in web_rows], min_delta=25.0)

    settling_sec = _settling_time_sec(web_rows)
    loop_ms_avg = statistics.mean([_safe_float(r.get("loop_ms")) for r in web_rows]) if web_rows else 0.0
    ctrl_cpu_avg = statistics.mean([_safe_float(r.get("ctrl_cpu_pct")) for r in web_rows]) if web_rows else 0.0
    ctrl_rss_max = max([_safe_float(r.get("ctrl_rss_mb")) for r in web_rows], default=0.0)

    return {
        "oom_crashes": float(max(all_oom_events, docker_oom_killed)),
        "restarts": float(docker_restarts),
        "avg_ms": avg_ms,
        "p95_ms": p95_ms,
        "p99_ms": p99_ms,
        "fail_pct": fail_pct,
        "rps": rps,
        "slo_break_pct": slo_break_pct,
        "crit_nr_throttled": float(crit_nr_throttled),
        "nr_throttled": float(total_nr_throttled),
        "throttled_ms": total_throttled_usec / 1000.0,
        "settling_sec": settling_sec,
        "bounces": float(bounces),
        "avg_mem_alloc_mb": avg_mem_alloc_mb,
        "avg_cpu_alloc_cores": avg_cpu_alloc_cores,
        "loop_ms": loop_ms_avg,
        "ctrl_cpu_pct": ctrl_cpu_avg,
        "ctrl_rss_mb": ctrl_rss_max,
    }


def analyze_all(results_dir: str, out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    grouped: dict[tuple[str, str], list[dict[str, float]]] = {}

    for method_dir in sorted(glob.glob(os.path.join(results_dir, "*"))):
        method = os.path.basename(method_dir)
        if method == "summary" or not os.path.isdir(method_dir):
            continue
        for scen_dir in sorted(glob.glob(os.path.join(method_dir, "*"))):
            scenario = os.path.basename(scen_dir)
            if not os.path.isdir(scen_dir):
                continue
            for trial_dir in sorted(glob.glob(os.path.join(scen_dir, "trial_*"))):
                grouped.setdefault((method, scenario), []).append(analyze_trial(trial_dir))

    if not grouped:
        print(f"No trial directories found under '{results_dir}'.")
        return

    # Reference static memory allocation per scenario for RAM saved %
    static_mem_ref = {
        scen: statistics.mean([t["avg_mem_alloc_mb"] for t in grouped[("static", scen)]])
        for (_, scen) in grouped
        if ("static", scen) in grouped
    }

    summary_rows: list[dict[str, Any]] = []
    keys = [
        "oom_crashes", "restarts", "rps", "fail_pct", "avg_ms", "p95_ms", "p99_ms",
        "slo_break_pct", "crit_nr_throttled", "nr_throttled", "throttled_ms",
        "settling_sec", "bounces", "loop_ms", "ctrl_cpu_pct", "ctrl_rss_mb",
    ]

    for (method, scenario), trials in sorted(grouped.items()):
        row: dict[str, Any] = {"method": method, "scenario": scenario, "n_trials": len(trials)}
        for k in keys:
            m, s = _mean_std([t[k] for t in trials])
            row[f"{k}_mean"] = round(m, 3)
            row[f"{k}_std"] = round(s, 3)
        ref_mem = static_mem_ref.get(scenario, 0.0)
        if ref_mem > 0:
            cur_mem = statistics.mean([t["avg_mem_alloc_mb"] for t in trials])
            row["ram_saved_pct"] = round(((ref_mem - cur_mem) / ref_mem) * 100.0, 2)
        else:
            row["ram_saved_pct"] = 0.0
        summary_rows.append(row)

    csv_out = os.path.join(out_dir, "summary_metrics.csv")
    with open(csv_out, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(summary_rows[0].keys()))
        writer.writeheader()
        writer.writerows(summary_rows)

    md_out = os.path.join(out_dir, "comparison_table.md")
    with open(md_out, "w", encoding="utf-8") as f:
        f.write("| Method | Scenario | OOM | Restarts | RPS | Fail (%) | Avg (ms) | P95 (ms) | P99 (ms) | SLO Break (%) | Crit Throttled | All Throttled | Settling (s) | Bounces | RAM Saved (%) | Loop (ms) | Ctrl CPU (%) | Ctrl RAM (MB) |\n")
        f.write("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
        for r in summary_rows:
            f.write(
                f"| {r['method']} | {r['scenario']} | {r['oom_crashes_mean']:.1f} | {r['restarts_mean']:.1f} "
                f"| {r['rps_mean']:.1f} | {r['fail_pct_mean']:.1f} "
                f"| {r['avg_ms_mean']:.1f} | {r['p95_ms_mean']:.1f} | {r['p99_ms_mean']:.1f} "
                f"| {r['slo_break_pct_mean']:.1f} | {r['crit_nr_throttled_mean']:.0f} | {r['nr_throttled_mean']:.0f} "
                f"| {r['settling_sec_mean']:.1f} | {r['bounces_mean']:.1f} | {r['ram_saved_pct']:.1f} "
                f"| {r['loop_ms_mean']:.2f} | {r['ctrl_cpu_pct_mean']:.2f} | {r['ctrl_rss_mb_mean']:.1f} |\n"
            )
    print("Wrote:", csv_out, "and", md_out)


def main() -> None:
    p = argparse.ArgumentParser(description="Analyze PSI-PID benchmark trial results")
    p.add_argument("--results-dir", type=str, default="results")
    p.add_argument("--out-dir", type=str, default="results/summary")
    args = p.parse_args()
    analyze_all(args.results_dir, args.out_dir)


if __name__ == "__main__":
    main()
