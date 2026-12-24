"""Container 1: Latency-sensitive FastAPI service backed by stateful PostgreSQL.

Exposes:
  - GET /health  : DB connectivity probe
  - GET /work    : Mixed DB query/write + bounded CPU work (target P95 <= 200 ms)
  - GET /metrics : Lightweight JSON sliding-window latency summary (< 1 ms)
"""

from collections import deque
import hashlib
import os
import random
import threading
import time

from fastapi import FastAPI, HTTPException
from psycopg2.pool import ThreadedConnectionPool

DB_HOST = os.getenv("DB_HOST", "stateful_db")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME", "appdb")
DB_USER = os.getenv("DB_USER", "postgres")
DB_PASS = os.getenv("DB_PASS", "postgres")
CPU_ITERS = int(os.getenv("CPU_WORK_ITERS", "4500"))
SLO_MS = float(os.getenv("SLO_MS", "200.0"))
WINDOW_SEC = float(os.getenv("METRICS_WINDOW_SEC", "10.0"))
METRICS_LOG_PATH = os.getenv("METRICS_LOG_PATH", "/dev/shm/psi_lat.log")

app = FastAPI(title="PSI-PID Web API Tier")

_pool: ThreadedConnectionPool | None = None
_log_lock = threading.Lock()
_log_fd: int | None = None


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is None:
        _pool = ThreadedConnectionPool(
            minconn=2,
            maxconn=35,
            host=DB_HOST,
            port=DB_PORT,
            dbname=DB_NAME,
            user=DB_USER,
            password=DB_PASS,
            connect_timeout=5,
        )
    return _pool


@app.on_event("startup")
def on_startup() -> None:
    global _log_fd
    try:
        import anyio
        anyio.to_thread.current_default_thread_limiter().total_tokens = 64
    except Exception:
        pass
    try:
        _log_fd = os.open(METRICS_LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    except OSError:
        _log_fd = None
    # Retry briefly until PostgreSQL finishes startup/init
    for _ in range(30):
        try:
            pool = _get_pool()
            conn = pool.getconn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1;")
                return
            finally:
                pool.putconn(conn)
        except Exception:
            time.sleep(1.0)


@app.on_event("shutdown")
def on_shutdown() -> None:
    if _pool is not None:
        _pool.closeall()


def _record_latency(lat_ms: float) -> None:
    now = time.time()
    line = f"{now:.3f},{lat_ms:.2f}\n".encode("ascii")
    if _log_fd is not None:
        try:
            os.write(_log_fd, line)
            return
        except OSError:
            pass
    with _log_lock:
        with open(METRICS_LOG_PATH, "ab") as f:
            f.write(line)


@app.get("/health")
def health() -> dict:
    try:
        pool = _get_pool()
        conn = pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM items;")
                count = cur.fetchone()[0]
            return {"status": "ok", "items": int(count)}
        finally:
            pool.putconn(conn)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/work")
def work(write_prob: float = 0.15) -> dict:
    t0 = time.perf_counter()
    cat = random.randint(0, 99)
    pool = _get_pool()
    conn = None
    try:
        conn = pool.getconn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, score, payload FROM items "
                "WHERE category = %s ORDER BY score DESC LIMIT 20;",
                (cat,),
            )
            rows = cur.fetchall()
            if random.random() < write_prob and rows:
                target_id = random.choice(rows)[0]
                cur.execute(
                    "UPDATE items SET score = score + 1 WHERE id = %s;",
                    (target_id,),
                )
        conn.commit()
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        if conn is not None:
            pool.putconn(conn)

    # Bounded CPU work in OpenSSL C (releases GIL across cores cleanly)
    digest = hashlib.pbkdf2_hmac("sha256", b"psi-pid-payload", b"psi-salt", CPU_ITERS)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    _record_latency(elapsed_ms)
    return {
        "rows": len(rows),
        "digest_prefix": digest[:4].hex(),
        "latency_ms": round(elapsed_ms, 2),
    }


@app.get("/metrics")
def metrics() -> dict:
    now = time.time()
    cutoff = now - WINDOW_SEC
    vals: list[float] = []
    if os.path.exists(METRICS_LOG_PATH):
        try:
            size = os.path.getsize(METRICS_LOG_PATH)
            with open(METRICS_LOG_PATH, "rb") as f:
                if size > 512 * 1024:
                    f.seek(size - 256 * 1024)
                    f.readline()
                for raw in f:
                    parts = raw.decode("ascii", errors="ignore").strip().split(",")
                    if len(parts) == 2:
                        ts, lat = float(parts[0]), float(parts[1])
                        if ts >= cutoff:
                            vals.append(lat)
        except Exception:
            pass
    vals.sort()

    n = len(vals)
    if n == 0:
        return {
            "window_sec": WINDOW_SEC,
            "count": 0,
            "avg_ms": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "slo_break_pct": 0.0,
        }

    def pct(p: float) -> float:
        idx = min(n - 1, max(0, int(round(p * (n - 1)))))
        return vals[idx]

    breaks = sum(1 for v in vals if v > SLO_MS)
    return {
        "window_sec": WINDOW_SEC,
        "count": n,
        "avg_ms": round(sum(vals) / n, 3),
        "p50_ms": round(pct(0.50), 3),
        "p95_ms": round(pct(0.95), 3),
        "p99_ms": round(pct(0.99), 3),
        "slo_break_pct": round((breaks / n) * 100.0, 3),
    }
