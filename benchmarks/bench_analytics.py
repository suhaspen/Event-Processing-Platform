"""Analytics summary latency on a large table: cache miss vs cache hit."""
from __future__ import annotations

import argparse
import time

import redis

import common


def seed(rows: int, days: int, user_key: str) -> None:
    with common.db() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE api_key = %s", (user_key,))
        user_id = cur.fetchone()[0]
        cur.execute(
            """
            INSERT INTO events (event_type, source, payload, occurred_at, created_at, user_id)
            SELECT 'bench.type_' || (i %% 20), 'benchmark',
                   json_build_object('order_id', i, 'amount', 42.5),
                   now() AT TIME ZONE 'utc' - (i::float8 / %s) * make_interval(days => %s),
                   now() AT TIME ZONE 'utc', %s
            FROM generate_series(1, %s) AS i
            """,
            (rows, days, user_id, rows),
        )
        cur.execute("VACUUM ANALYZE events")


def clear_cache(r: redis.Redis) -> None:
    keys = list(r.scan_iter("analytics:*"))
    if keys:
        r.delete(*keys)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--label", required=True)
    p.add_argument("--rows", type=int, default=1_000_000)
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--misses", type=int, default=30)
    p.add_argument("--hits", type=int, default=500)
    a = p.parse_args()

    common.reset()
    key = common.create_user()
    print(f"seeding {a.rows} rows")
    seed(a.rows, a.days, key)
    client = common.Client(key)
    cache = redis.Redis(port=common.REDIS_PORT, db=common.CACHE_DB)

    def timed(path: str, want_cached: bool) -> tuple[float, dict]:
        t0 = time.perf_counter()
        body = client.json("GET", path)
        elapsed = time.perf_counter() - t0
        if body["cached"] is not want_cached:
            raise RuntimeError(f"expected cached={want_cached}")
        return elapsed, body

    results = []
    # One window that matches a small share of the table, one that matches all of it.
    for hours in (24, (a.days + 1) * 24):
        path = f"/analytics/summary?window_hours={hours}"
        clear_cache(cache)
        client.json("GET", path)  # warm Postgres buffers
        misses = []
        for _ in range(a.misses):
            clear_cache(cache)
            elapsed, body = timed(path, False)
            misses.append(elapsed)
        hits = []
        while len(hits) < a.hits:
            if len(hits) % 100 == 0:  # refill well inside the cache TTL
                clear_cache(cache)
                timed(path, False)
            hits.append(timed(path, True)[0])
        row = {
            "window_hours": hours,
            "rows_in_window": body["total_events"],
            "miss": {"samples": len(misses), "latency_ms": common.latency_ms(misses)},
            "hit": {"samples": len(hits), "latency_ms": common.latency_ms(hits)},
        }
        print(f"  {row}", flush=True)
        results.append(row)
    common.save(a.label, "analytics_summary",
                {"table_rows": a.rows, "spread_days": a.days, "concurrency": 1, "users": 1,
                 "event_types": 20, "note": "Postgres buffers warm; Redis cache cleared per miss"},
                results)


if __name__ == "__main__":
    main()
