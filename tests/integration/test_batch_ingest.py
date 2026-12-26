"""Batch ingest semantics on PostgreSQL, including batches that race each other."""
from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from sqlalchemy import event, text

from app.api import deps
from app.main import app
from app.repositories.event_repository import EventRepository, NewEvent
from app.services.processors.registry import build_default_processors

OWNER = {"X-API-Key": "tester-key"}
OTHER = {"X-API-Key": "other-key"}


def _item(key: str | None, n: int) -> dict:
    return {"event_type": f"t{n}", "source": "s", "payload": {"n": n}, "idempotency_key": key}


def _post(client, keys: list[str | None], headers=OWNER) -> dict:
    body = {"events": [_item(k, n) for n, k in enumerate(keys)]}
    r = client.post("/api/v1/events/batch", json=body, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _count(pg_engine, table: str = "events") -> int:
    with pg_engine.connect() as conn:
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


def test_order_flags_and_content(pg_client, pg_engine) -> None:
    earlier = _post(pg_client, ["seen"])["items"][0]

    # Keys are deliberately unsorted, with unkeyed events and duplicates mixed in.
    keys = ["z", None, "seen", "a", "z", None, "m", "a", "seen"]
    body = _post(pg_client, keys)
    items = body["items"]

    assert [i["idempotency_key"] for i in items] == keys
    assert [i["deduplicated"] for i in items] == [
        False, False, True, False, True, False, False, True, True,
    ]
    assert (body["count"], body["created_count"], body["deduplicated_count"]) == (9, 5, 4)
    # A duplicate returns the stored event, not the content that was resent.
    assert items[4] == {**items[0], "deduplicated": True}
    assert items[7] == {**items[3], "deduplicated": True}
    assert items[2] == items[8] == {**earlier, "deduplicated": True}
    for n in (0, 1, 3, 5, 6):
        assert (items[n]["event_type"], items[n]["payload"]) == (f"t{n}", {"n": n})
    # New events get increasing ids in request order.
    new_ids = [items[n]["id"] for n in (0, 1, 3, 5, 6)]
    assert new_ids == sorted(new_ids)
    assert _count(pg_engine) == 6

    # The response must match what was stored.
    for item in items:
        stored = pg_client.get(f"/api/v1/events/{item['id']}", headers=OWNER).json()
        assert stored == {**item, "deduplicated": False}


def test_same_keys_from_another_user_are_new(pg_client, pg_engine) -> None:
    mine = _post(pg_client, ["a", "b"])
    theirs = _post(pg_client, ["a", "b"], headers=OTHER)
    assert theirs["created_count"] == 2
    assert not {i["id"] for i in mine["items"]} & {i["id"] for i in theirs["items"]}


def test_statement_count_does_not_grow_with_batch_size(pg_client, pg_engine, redis_client) -> None:
    app.dependency_overrides[deps.get_processor_chain] = build_default_processors
    statements: list[str] = []

    def record(conn, cursor, statement, params, context, executemany) -> None:
        statements.append(statement)

    def cost(keys: list[str | None]) -> int:
        statements.clear()
        _post(pg_client, keys)
        return len(statements)

    event.listen(pg_engine, "before_cursor_execute", record)
    try:
        small = cost(["dup", "dup"] + [f"s{i}" for i in range(8)])
        large = cost(["dup", "dup"] + [f"l{i}" for i in range(498)])
    finally:
        event.remove(pg_engine, "before_cursor_execute", record)
    assert large <= small + 1  # +1: only the second batch has to look up a stored duplicate
    assert large <= 8
    # Processor results are still written, once per new event.
    assert _count(pg_engine, "event_processor_results") == _count(pg_engine) == 507


@pytest.mark.parametrize("order", ["opposite", "shuffled"])
def test_overlapping_concurrent_batches(pg_client, pg_engine, order) -> None:
    """Correct results under contention. The lock order itself is proven by the next test."""
    batches, rounds, size = 8, 5, 100
    barrier = threading.Barrier(batches, timeout=30)

    def worker(n: int) -> list[dict]:
        rng = random.Random(n)
        out = []
        for r in range(rounds):
            keys: list[str | None] = [f"r{r}-{i}" for i in range(size)]
            if order == "shuffled":
                rng.shuffle(keys)
            elif n % 2:
                keys.reverse()
            barrier.wait()
            body = _post(pg_client, keys)
            assert [i["idempotency_key"] for i in body["items"]] == keys
            out.extend(body["items"])
        return out

    with ThreadPoolExecutor(batches) as pool:
        items = [i for result in pool.map(worker, range(batches)) for i in result]

    assert _count(pg_engine) == rounds * size
    ids: dict[str, set[int]] = {}
    created: dict[str, int] = {}
    for i in items:
        ids.setdefault(i["idempotency_key"], set()).add(i["id"])
        created[i["idempotency_key"]] = created.get(i["idempotency_key"], 0) + (not i["deduplicated"])
    assert all(len(v) == 1 for v in ids.values())
    assert set(created.values()) == {1}


def test_batch_takes_key_locks_in_sorted_order(pg_sessions, pg_engine) -> None:
    """
    Forces the interleaving that deadlocks if a batch inserts keys in request order.

    A holds "m". B, sent as z, m, a, blocks on "m". A then needs "z": had B inserted "z"
    first, each would now wait for the other.
    """

    def insert(db, keys: list[str]) -> list[bool]:
        rows = [NewEvent("t", None, {}, datetime(2026, 1, 1), k) for k in keys]
        return [created for _, created in EventRepository(db).insert_batch(rows, user_id=1)]

    def run_b() -> list[bool]:
        with pg_sessions() as db:
            created = insert(db, ["z", "m", "a"])
            db.commit()
            return created

    def b_is_blocked() -> bool:
        with pg_engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ).scalar_one() == 1

    with ThreadPoolExecutor(1) as pool, pg_sessions() as a:
        assert insert(a, ["m"]) == [True]
        b = pool.submit(run_b)
        deadline = time.monotonic() + 10
        while not b_is_blocked():
            assert time.monotonic() < deadline, "B never blocked on A's key"
            time.sleep(0.01)
        assert insert(a, ["z"]) == [True]
        a.commit()
        # B lost "z" and "m" to A, and still created "a".
        assert b.result(timeout=10) == [False, False, True]
    assert _count(pg_engine) == 3
