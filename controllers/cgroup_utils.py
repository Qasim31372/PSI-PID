"""Lightweight Linux cgroups v2 and PSI sysfs utilities (Python 3.10+ stdlib only).

Supports both standard Ubuntu systemd slice layout:
  /sys/fs/cgroup/system.slice/docker-<id>.scope/
and cgroupfs / WSL2 layouts:
  /sys/fs/cgroup/docker/<id>/
with automatic fallback via /proc/<pid>/cgroup.
"""

from dataclasses import dataclass
import json
import os
import subprocess
import threading
import time
import urllib.request


@dataclass
class ContainerCgroup:
    name: str
    role: str  # "web", "db", or "worker"
    container_id: str
    pid: int
    cgroup_dir: str


def _parse_key_values(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


def read_psi_some_avg10(pressure_file: str) -> float:
    """Return 'some avg10' percentage (0.0-100.0) from a cgroups v2 PSI file."""
    with open(pressure_file, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("some "):
                for token in line.split():
                    if token.startswith("avg10="):
                        return float(token.split("=", 1)[1])
    return 0.0


def read_cpu_stat(cgroup_dir: str) -> dict[str, int]:
    """Read usage_usec, nr_throttled, throttled_usec from cpu.stat."""
    with open(os.path.join(cgroup_dir, "cpu.stat"), "r", encoding="utf-8") as f:
        return _parse_key_values(f.read())


def read_memory_current(cgroup_dir: str) -> int:
    with open(os.path.join(cgroup_dir, "memory.current"), "r", encoding="utf-8") as f:
        return int(f.read().strip())


def read_memory_stat_inactive_file(cgroup_dir: str) -> int:
    with open(os.path.join(cgroup_dir, "memory.stat"), "r", encoding="utf-8") as f:
        stats = _parse_key_values(f.read())
    return stats.get("inactive_file", 0)


def read_memory_events(cgroup_dir: str) -> dict[str, int]:
    with open(os.path.join(cgroup_dir, "memory.events"), "r", encoding="utf-8") as f:
        return _parse_key_values(f.read())


def read_limit_value(path: str, host_ram_bytes: int) -> int:
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    if raw == "max":
        return host_ram_bytes
    return int(raw)


def read_cpu_weight(cgroup_dir: str) -> int:
    with open(os.path.join(cgroup_dir, "cpu.weight"), "r", encoding="utf-8") as f:
        return int(f.read().strip())


def write_cpu_weight(cgroup_dir: str, weight: int) -> None:
    clamped = max(1, min(10000, int(weight)))
    with open(os.path.join(cgroup_dir, "cpu.weight"), "w", encoding="utf-8") as f:
        f.write(f"{clamped}\n")


def write_cpu_max(cgroup_dir: str, quota_us: int | None, period_us: int = 100000) -> None:
    """Write cpu.max. Pass quota_us=None for 'max' (zero hard throttling)."""
    val = "max" if quota_us is None else str(max(1000, int(quota_us)))
    with open(os.path.join(cgroup_dir, "cpu.max"), "w", encoding="utf-8") as f:
        f.write(f"{val} {int(period_us)}\n")


def write_memory_high(cgroup_dir: str, bytes_val: int) -> None:
    with open(os.path.join(cgroup_dir, "memory.high"), "w", encoding="utf-8") as f:
        f.write(f"{max(4 * 1024 * 1024, int(bytes_val))}\n")


def write_memory_max(cgroup_dir: str, bytes_val: int) -> None:
    with open(os.path.join(cgroup_dir, "memory.max"), "w", encoding="utf-8") as f:
        f.write(f"{max(8 * 1024 * 1024, int(bytes_val))}\n")


def read_host_ram_bytes() -> int:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return kb * 1024
    except FileNotFoundError:
        pass
    return 8 * 1024 * 1024 * 1024


def read_host_cpu_count() -> int:
    return os.cpu_count() or 4


def resolve_container_cgroup(
    name: str,
    role: str,
    cgroup_root: str = "/sys/fs/cgroup",
) -> ContainerCgroup:
    """Resolve running Docker container ID, PID, and cgroups v2 directory once at startup."""
    out = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.Id}} {{.State.Pid}}", name],
        text=True,
    ).strip()
    cid, pid_str = out.split()
    pid = int(pid_str)
    if pid <= 0:
        raise RuntimeError(f"Container '{name}' is not running (pid={pid}).")

    candidates = [
        os.path.join(cgroup_root, "system.slice", f"docker-{cid}.scope"),
        os.path.join(cgroup_root, "docker", cid),
    ]
    proc_cgroup = f"/proc/{pid}/cgroup"
    if os.path.exists(proc_cgroup):
        with open(proc_cgroup, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("0::"):
                    rel = line.split("::", 1)[1].strip().lstrip("/")
                    candidates.append(os.path.join(cgroup_root, rel))

    for cand in candidates:
        if os.path.isdir(cand) and os.path.exists(os.path.join(cand, "cpu.stat")):
            return ContainerCgroup(name=name, role=role, container_id=cid, pid=pid, cgroup_dir=cand)

    raise FileNotFoundError(
        f"Could not find cgroups v2 directory for container '{name}' ({cid[:12]}). "
        f"Checked: {candidates}"
    )


def inspect_docker_safety(name: str) -> dict[str, int | bool]:
    """Query RestartCount and State.OOMKilled via docker inspect."""
    out = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.RestartCount}} {{.State.OOMKilled}}", name],
        text=True,
    ).strip()
    restarts_str, oom_str = out.split()
    return {
        "restart_count": int(restarts_str),
        "oom_killed": oom_str.lower() == "true",
    }


def fetch_web_metrics(url: str, timeout: float = 0.35) -> dict[str, float]:
    """Fetch web-tier latency summary via stdlib urllib."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return {
            "count": float(data.get("count", 0)),
            "avg_ms": float(data.get("avg_ms", 0.0)),
            "p95_ms": float(data.get("p95_ms", 0.0)),
            "p99_ms": float(data.get("p99_ms", 0.0)),
            "slo_break_pct": float(data.get("slo_break_pct", 0.0)),
        }
    except Exception:
        return {"count": 0.0, "avg_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "slo_break_pct": 0.0}


class AsyncWebMetricsReader:
    """Polls /metrics in a daemon thread so the 2s control loop never stalls on HTTP."""

    def __init__(self, url: str, poll_interval: float = 0.5) -> None:
        self._url = url
        self._interval = poll_interval
        self._lock = threading.Lock()
        self._latest: dict[str, float] = {
            "count": 0.0, "avg_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "slo_break_pct": 0.0
        }
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            data = fetch_web_metrics(self._url, timeout=0.4)
            with self._lock:
                self._latest = data
            self._stop.wait(self._interval)

    def get(self) -> dict[str, float]:
        with self._lock:
            return dict(self._latest)

    def stop(self) -> None:
        self._stop.set()


class SelfOverheadTracker:
    """Measures controller process host CPU % and RSS MB via /proc/self."""

    def __init__(self) -> None:
        self._clk_tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        self._ncpu = read_host_cpu_count()
        self._prev_cpu_sec = self._read_proc_cpu_sec()
        self._prev_wall = time.monotonic()

    def _read_proc_cpu_sec(self) -> float:
        try:
            with open("/proc/self/stat", "r", encoding="utf-8") as f:
                data = f.read()
            rparen = data.rfind(")")
            fields = data[rparen + 2 :].split()
            utime = int(fields[11])
            stime = int(fields[12])
            return (utime + stime) / float(self._clk_tck)
        except Exception:
            return 0.0

    def _read_rss_mb(self) -> float:
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        kb = int(line.split()[1])
                        return kb / 1024.0
        except Exception:
            pass
        return 0.0

    def sample(self) -> tuple[float, float]:
        """Return (host_cpu_pct, rss_mb)."""
        now_wall = time.monotonic()
        now_cpu = self._read_proc_cpu_sec()
        dt_wall = max(1e-6, now_wall - self._prev_wall)
        d_cpu = max(0.0, now_cpu - self._prev_cpu_sec)
        self._prev_wall = now_wall
        self._prev_cpu_sec = now_cpu
        host_cpu_pct = (d_cpu / (dt_wall * self._ncpu)) * 100.0
        return round(host_cpu_pct, 3), round(self._read_rss_mb(), 2)
