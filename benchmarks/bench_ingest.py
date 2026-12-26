"""Single-event and batch ingest throughput and latency."""
from __future__ import annotations

import argparse
import json
import uuid

import common

EVENT_TYPES = [f"bench.type_{i}" for i in range(20)]


def event() -> dict:
    key = uuid.uuid4().hex
    return {
        "event_type": EVENT_TYPES[int(key[:4], 16) % len(EVENT_TYPES)],
        "source": "benchmark",
        "payload": {"order_id": key, "amount": 42.5, "currency": "USD", "items": [1, 2, 3]},
        "idempotency_key": key,
    }


def single_body() -> bytes:
    return json.dumps(event()).encode()


def batch_body(size: int) -> bytes:
    return json.dumps({"events": [event() for _ in range(size)]}).encode()


def scenario(api_key: str, reps: int, batch_size: int | None, **load) -> dict:
    path = "/events/batch" if batch_size else "/events"
    make = (lambda: batch_body(batch_size)) if batch_size else single_body
    runs = []
    for _ in range(reps):
        common.reset()
        common.run_load(api_key, path, make, concurrency=load["concurrency"],
                        total_requests=load["concurrency"] * (1 if batch_size else 20))
        before = common.count_events()
        run = common.run_load(api_key, path, make, **load)
        run["celery_backlog_at_end"] = common.queue_depth()
        run["outbox_backlog_at_end"] = common.outbox_depth()
        run["rows_added"] = common.count_events() - before
        expected = run["ok"] * (batch_size or 1)
        run["rows_match_responses"] = run["rows_added"] == expected
        if batch_size:
            run["events_per_s"] = round(expected / run["wall_s"], 1)
        runs.append(run)
        print(f"  c={load['concurrency']} {run}", flush=True)
    summary = {
        "requests_per_s": common.median_of(runs, "requests_per_s"),
        "p50_ms": common.median_of(runs, "latency_ms", "p50"),
        "failed_total": sum(r["failed"] for r in runs),
    }
    if batch_size:
        summary["events_per_s"] = common.median_of(runs, "events_per_s")
    else:  # batch runs have too few requests for a meaningful p95
        summary["p95_ms"] = common.median_of(runs, "latency_ms", "p95")
    return {"concurrency": load["concurrency"], "median_of_runs": summary, "runs": runs}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--label", required=True)
    p.add_argument("--mode", choices=["celery", "inline"], required=True,
                   help="how the running API is configured (recorded, not changed)")
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--duration", type=float, default=8)
    p.add_argument("--single-concurrency", type=int, nargs="*", default=[1, 8, 32])
    p.add_argument("--batch-concurrency", type=int, nargs="*", default=[1, 4])
    p.add_argument("--batch-size", type=int, default=500)
    p.add_argument("--batches-per-client", type=int, default=5)
    a = p.parse_args()

    key = common.create_user()
    base = {"mode": a.mode, "reps": a.reps, "starting_rows": 0,
            "note": "every event has a unique idempotency key; tables are emptied before each run"}

    print(f"single ingest ({a.mode})")
    single = [scenario(key, a.reps, None, concurrency=c, duration_s=a.duration)
              for c in a.single_concurrency]
    common.save(a.label, f"single_ingest_{a.mode}", {**base, "duration_s": a.duration}, single)

    print(f"batch ingest ({a.mode})")
    batch = [scenario(key, a.reps, a.batch_size, concurrency=c,
                      total_requests=c * a.batches_per_client)
             for c in a.batch_concurrency]
    common.save(a.label, f"batch_ingest_{a.mode}",
                {**base, "batch_size": a.batch_size,
                 "batches_per_client": a.batches_per_client}, batch)


if __name__ == "__main__":
    main()
