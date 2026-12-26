"""Shared helpers: load generator, environment capture and state reset."""
from __future__ import annotations

import http.client
import json
import math
import os
import platform
import statistics
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import psycopg2
import redis

REPO = Path(__file__).resolve().parent.parent
HOST, PORT = "127.0.0.1", int(os.getenv("BENCH_API_PORT", "18000"))
DSN = os.getenv(
    "BENCH_DSN",
    "postgresql://postgres:postgres@127.0.0.1:15432/event_platform_bench",
)
REDIS_PORT = int(os.getenv("BENCH_REDIS_PORT", "16379"))
CACHE_DB, BROKER_DB, RESULT_DB = 0, 1, 2
API = "/api/v1"


class Client:
    """One keep-alive connection. Not thread-safe; use one per thread."""

    def __init__(self, api_key: str | None = None) -> None:
        self._conn = http.client.HTTPConnection(HOST, PORT, timeout=120)
        self._headers = {"Content-Type": "application/json"}
        if api_key:
            self._headers["X-API-Key"] = api_key

    def request(self, method: str, path: str, body: bytes | None = None) -> tuple[int, bytes]:
        try:
            self._conn.request(method, API + path, body=body, headers=self._headers)
            resp = self._conn.getresponse()
            return resp.status, resp.read()
        except (OSError, http.client.HTTPException):
            self._conn.close()
            return 0, b""

    def json(self, method: str, path: str, body: Any = None) -> Any:
        raw = json.dumps(body).encode() if body is not None else None
        status, data = self.request(method, path, raw)
        if status >= 400 or status == 0:
            raise RuntimeError(f"{method} {path} -> {status}: {data[:300]!r}")
        return json.loads(data)


def create_user() -> str:
    """Sign up a throwaway user and return its API key."""
    creds = {"email": f"bench-{uuid.uuid4().hex[:12]}@example.com", "password": "bench-password"}
    c = Client()
    c.json("POST", "/auth/signup", creds)
    return c.json("POST", "/auth/login", creds)["api_key"]


@contextmanager
def db():
    """Autocommit connection. psycopg2's own ``with conn`` would open a transaction."""
    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    try:
        yield conn
    finally:
        conn.close()


def reset() -> None:
    """Empty event tables, cache and task queue. Refuses any non-benchmark database."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        name = cur.fetchone()[0]
        if not name.endswith("_bench"):
            raise SystemExit(f"refusing to truncate database {name!r}: name must end in _bench")
        # Delete queue keys individually: FLUSHDB would drop kombu's queue bindings.
        redis.Redis(port=REDIS_PORT, db=BROKER_DB).delete("celery", "unacked", "unacked_index")
        time.sleep(1.5)  # let the worker finish any task it already holds
        cur.execute(
            "TRUNCATE events, event_processor_results, analytics_snapshots, event_outbox, "
            "event_counters, outbox_outcomes RESTART IDENTITY CASCADE"
        )
        cur.execute("CHECKPOINT")
    redis.Redis(port=REDIS_PORT, db=CACHE_DB).flushdb()
    redis.Redis(port=REDIS_PORT, db=RESULT_DB).flushdb()


def queue_depth() -> int:
    """Celery tasks waiting plus tasks delivered to a worker but not acknowledged."""
    r = redis.Redis(port=REDIS_PORT, db=BROKER_DB)
    return r.llen("celery") + r.hlen("unacked")


def _scalar(sql: str) -> int:
    with db() as conn, conn.cursor() as cur:
        cur.execute(sql)
        return int(cur.fetchone()[0])


def outbox_depth() -> int:
    return _scalar("SELECT count(*) FROM event_outbox")


def processed_count() -> int:
    return _scalar("SELECT coalesce(sum(processed), 0) FROM event_counters")


def wait_for_outbox(timeout_s: float = 120) -> None:
    deadline = time.monotonic() + timeout_s
    while outbox_depth():
        if time.monotonic() > deadline:
            raise RuntimeError(f"outbox still holds {outbox_depth()} events")
        time.sleep(0.1)


def count_events() -> int:
    return _scalar("SELECT count(*) FROM events")


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile: always an observed value, never interpolated."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def latency_ms(seconds: list[float]) -> dict[str, float | None]:
    out = {}
    for name, value in (
        ("p50", percentile(seconds, 50)),
        ("p95", percentile(seconds, 95)),
        ("p99", percentile(seconds, 99)),
        ("max", max(seconds, default=None)),
    ):
        out[name] = None if value is None else round(value * 1000, 2)
    return out


def run_load(
    api_key: str,
    path: str,
    make_body: Callable[[], bytes],
    *,
    concurrency: int,
    duration_s: float | None = None,
    total_requests: int | None = None,
) -> dict[str, Any]:
    """
    Closed-loop load: each thread sends its next request when the last one returns.

    Stops starting requests after ``duration_s`` or once ``total_requests`` were sent.
    Latency covers successful requests only; failures are counted separately.
    """
    lock = threading.Lock()
    remaining = total_requests if total_requests is not None else math.inf
    ok: list[float] = []
    statuses: dict[str, int] = {}
    barrier = threading.Barrier(concurrency + 1)
    started = [0.0]

    def work() -> None:
        nonlocal remaining
        client = Client(api_key)
        client.request("GET", "/health/live")  # open the connection before timing
        mine: list[float] = []
        codes: dict[str, int] = {}
        barrier.wait()
        while True:
            if duration_s is not None and time.perf_counter() - started[0] >= duration_s:
                break
            with lock:
                if remaining <= 0:
                    break
                remaining -= 1
            body = make_body()
            t0 = time.perf_counter()
            status, _ = client.request("POST", path, body)
            elapsed = time.perf_counter() - t0
            codes[str(status)] = codes.get(str(status), 0) + 1
            if status == 200:
                mine.append(elapsed)
        with lock:
            ok.extend(mine)
            for k, v in codes.items():
                statuses[k] = statuses.get(k, 0) + v

    threads = [threading.Thread(target=work) for _ in range(concurrency)]
    for t in threads:
        t.start()
    started[0] = time.perf_counter()
    cpu0 = time.process_time()
    barrier.wait()
    for t in threads:
        t.join()
    wall = time.perf_counter() - started[0]
    return {
        "wall_s": round(wall, 3),
        "ok": len(ok),
        "failed": sum(statuses.values()) - len(ok),
        "statuses": statuses,
        "requests_per_s": round(len(ok) / wall, 1),
        "latency_ms": latency_ms(ok),
        # Near 1.0 would mean the Python load generator is the bottleneck.
        "client_cpu_cores": round((time.process_time() - cpu0) / wall, 2),
    }


def median_of(reps: list[dict[str, Any]], *keys: str) -> float | None:
    values = []
    for rep in reps:
        v: Any = rep
        for k in keys:
            v = v[k]
        if v is not None:
            values.append(v)
    return round(statistics.median(values), 2) if values else None


def _sh(*cmd: str) -> str:
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True).stdout.strip()


def environment() -> dict[str, Any]:
    cpu = platform.processor()
    mem_gb = None
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
        mem_kb = int(Path("/proc/meminfo").read_text().split()[1])
        mem_gb = round(mem_kb / 1024 / 1024, 1)
    except OSError:
        pass
    with db() as conn, conn.cursor() as cur:
        cur.execute("SHOW server_version")
        pg = cur.fetchone()[0]
        cur.execute("SHOW synchronous_commit")
        sync_commit = cur.fetchone()[0]
    dirty = [
        line
        for line in _sh("git", "status", "--porcelain").splitlines()
        if "benchmarks/results" not in line
    ]
    return {
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": _sh("git", "rev-parse", "HEAD"),
        "uncommitted_changes": bool(dirty),
        "cpu": cpu,
        "logical_cpus": os.cpu_count(),
        "memory_gb": mem_gb,
        "os": platform.platform(),
        "postgres": pg,
        "synchronous_commit": sync_commit,
        "redis": redis.Redis(port=REDIS_PORT).info("server")["redis_version"],
        "topology": "client, API (1 uvicorn process), workers, Postgres and Redis share one machine",
    }


def save(label: str, name: str, config: dict[str, Any], results: Any) -> None:
    out = REPO / "benchmarks" / "results" / label
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{name}.json"
    doc = {"benchmark": name, "environment": environment(), "config": config, "results": results}
    path.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"wrote {path.relative_to(REPO)}")
