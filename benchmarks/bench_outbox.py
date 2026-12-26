"""Outbox worker: how fast it drains a backlog, and how long an event waits when ingested."""
from __future__ import annotations

import argparse
import time

import bench_ingest
import common


def drain(events: int) -> dict:
    """
    Queue ``events`` in one commit, then time one worker from its first commit to its last.

    Timing from the first commit leaves out the worker's wait for its next poll, which is
    random and as long as a small drain. Progress is read from the counters because
    counting a large outbox would compete with the worker.
    """
    common.reset()
    with common.db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            WITH e AS (
                INSERT INTO events (event_type, payload, occurred_at, created_at)
                SELECT 'bench.type_' || (i %% 20), '{"amount": 42.5}',
                       now() AT TIME ZONE 'utc', now() AT TIME ZONE 'utc'
                FROM generate_series(1, %s) i RETURNING id
            ) INSERT INTO event_outbox (event_id) SELECT id FROM e
            """,
            (events,),
        )
    while not (first := common.processed_count()):
        time.sleep(0.01)
    start = time.perf_counter()
    while (done := common.processed_count()) < events:
        time.sleep(0.01)
    wall = time.perf_counter() - start
    if done != events or common.outbox_depth():
        raise RuntimeError("counter does not match the events processed")
    return {"events": events, "wall_s": round(wall, 2),
            "events_per_s": round((events - first) / wall, 1)}


def delay(api_key: str, *, concurrency: int, pause_s: float, duration_s: float) -> dict:
    """Time from the event row being created to its processor result being created."""
    common.reset()

    def body() -> bytes:
        time.sleep(pause_s)
        return bench_ingest.single_body()

    run = common.run_load(api_key, "/events", body, concurrency=concurrency, duration_s=duration_s)
    backlog = common.outbox_depth()
    common.wait_for_outbox()
    with common.db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT extract(epoch FROM r.created_at - e.created_at)::float8 "
            "FROM event_processor_results r JOIN events e ON e.id = r.event_id"
        )
        waits = [row[0] for row in cur.fetchall()]
    return {"concurrency": concurrency, "ingest_requests_per_s": run["requests_per_s"],
            "samples": len(waits), "backlog_at_end": backlog,
            "ingest_to_processed_ms": common.latency_ms(waits)}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--label", required=True)
    p.add_argument("--events", type=int, default=20_000)
    p.add_argument("--reps", type=int, default=3)
    a = p.parse_args()

    runs = [drain(a.events) for _ in range(a.reps)]
    for r in runs:
        print(f"  drain {r}", flush=True)
    key = common.create_user()
    delays = {
        "light_load": delay(key, concurrency=1, pause_s=0.1, duration_s=10),
        "saturated": delay(key, concurrency=8, pause_s=0, duration_s=10),
    }
    print(f"  {delays}")
    common.save(a.label, "outbox", {"workers": 1, "reps": a.reps},
                {"median_drain_events_per_s": common.median_of(runs, "events_per_s"),
                 "drain_runs": runs, "delay": delays})


if __name__ == "__main__":
    main()
