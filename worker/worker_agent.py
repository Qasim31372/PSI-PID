"""Container 3: Greedy batch worker controllable via HTTP or direct exec.

Stays alive cleanly with zero restarts while running controlled CPU/RAM
stress-ng bursts or FFMPEG workloads during contention experiments.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
import subprocess
import threading

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_mode = "idle"


def _stop_current() -> None:
    global _proc, _mode
    with _lock:
        if _proc is not None and _proc.poll() is None:
            try:
                os.killpg(os.getpgid(_proc.pid), signal.SIGTERM)
                _proc.wait(timeout=5)
            except Exception:
                try:
                    os.killpg(os.getpgid(_proc.pid), signal.SIGKILL)
                except Exception:
                    pass
        _proc = None
        _mode = "idle"


def _start_stress(cpu_workers: int, vm_workers: int, vm_bytes: str, timeout_s: int) -> int:
    global _proc, _mode
    _stop_current()
    cmd = [
        "stress-ng",
        "--cpu", str(cpu_workers),
        "--vm", str(vm_workers),
        "--vm-bytes", str(vm_bytes),
        "--vm-keep",
        "--timeout", f"{timeout_s}s",
    ]
    with _lock:
        _proc = subprocess.Popen(cmd, preexec_fn=os.setsid)
        _mode = f"stress-ng(cpu={cpu_workers},vm={vm_workers},bytes={vm_bytes},t={timeout_s}s)"
        return _proc.pid


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        with _lock:
            running = _proc is not None and _proc.poll() is None
            mode = _mode if running else "idle"
        self._send_json(200, {"status": "ok", "running": running, "mode": mode})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/start":
            pid = _start_stress(
                cpu_workers=int(body.get("cpu", 4)),
                vm_workers=int(body.get("vm", 2)),
                vm_bytes=str(body.get("vm_bytes", "512M")),
                timeout_s=int(body.get("timeout", 180)),
            )
            self._send_json(200, {"started": True, "pid": pid, "mode": _mode})
        elif self.path == "/stop":
            _stop_current()
            self._send_json(200, {"stopped": True})
        else:
            self._send_json(404, {"error": "unknown endpoint"})

    def log_message(self, fmt: str, *args) -> None:
        return


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 8001), Handler)
    server.serve_forever()
