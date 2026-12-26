"""Send N simultaneous requests with the same idempotency key, for many keys."""
from __future__ import annotations

import argparse
import json
import threading
import time
import uuid

import redis

import common


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--label", required=True)
    p.add_argument("--keys", type=int, default=100)
    p.add_argument("--duplicates", type=int, default=40)
    a = p.parse_args()

    common.reset()
    api_key = common.create_user()
    keys = [f"idem-{uuid.uuid4().hex}" for _ in range(a.keys)]
    barrier = threading.Barrier(a.duplicates)
    answers: dict[str, list[tuple[int, int | None, bool | None]]] = {k: [] for k in keys}
    latencies: list[float] = []
    lock = threading.Lock()

    def work() -> None:
        client = common.Client(api_key)
        client.request("GET", "/health/live")
        for key in keys:
            body = json.dumps({"event_type": "bench.idem", "idempotency_key": key}).encode()
            barrier.wait()  # every thread releases together, once per key
            t0 = time.perf_counter()
            status, raw = client.request("POST", "/events", body)
            elapsed = time.perf_counter() - t0
            data = json.loads(raw) if status == 200 else {}
            with lock:
                answers[key].append((status, data.get("id"), data.get("deduplicated")))
                if status == 200:
                    latencies.append(elapsed)

    threads = [threading.Thread(target=work) for _ in range(a.duplicates)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0

    with common.db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT idempotency_key, count(*) FROM events "
            "WHERE idempotency_key = ANY(%s) GROUP BY 1", (keys,))
        rows = dict(cur.fetchall())
    counter = redis.Redis(port=common.REDIS_PORT, db=common.CACHE_DB).get(
        "platform:events_ingested_total")
    flat = [x for v in answers.values() for x in v]
    result = {
        "requests": len(flat),
        "non_200_responses": sum(1 for s, _, _ in flat if s != 200),
        "rows_created": sum(rows.values()),
        "keys_with_exactly_one_row": sum(1 for k in keys if rows.get(k) == 1),
        "keys_where_all_responses_share_one_id": sum(
            1 for v in answers.values()
            if len(v) == a.duplicates and len({i for _, i, _ in v}) == 1 and v[0][1] is not None),
        "keys_with_exactly_one_created_response": sum(
            1 for v in answers.values() if sum(1 for _, _, d in v if d is False) == 1),
        "ingest_counter": int(counter or 0),
        "wall_s": round(wall, 2),
        "latency_ms": common.latency_ms(latencies),
    }
    print(f"  {result}")
    common.save(a.label, "idempotency", {"keys": a.keys, "simultaneous_duplicates": a.duplicates},
                result)


if __name__ == "__main__":
    main()
