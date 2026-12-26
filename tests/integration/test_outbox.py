"""Outbox behaviour: atomic enqueue, leases, retries, dead letters and API status."""
from __future__ import annotations

import threading

import pytest
from sqlalchemy import event, text

from app.repositories.event_counter_repository import EventCounterRepository
from app.repositories.outbox_repository import OutboxRepository
from app.services.event_ingestion_service import EventIngestionService
from app.schemas.events import EventCreate
from app.services.processors.base_processor import BaseProcessor, ProcessorResult
from app.services.processors.registry import build_default_processors
from app.workers.outbox import OutboxConfig, OutboxWorker, backoff_delay

OWNER = {"X-API-Key": "tester-key"}
OTHER = {"X-API-Key": "other-key"}
FAST = OutboxConfig(lease_seconds=30, max_attempts=3, backoff_base_seconds=0)


class Faulty(BaseProcessor):
    """Fails for event type "bad" while ``broken``; otherwise counts like the real one."""

    name = "faulty"

    def __init__(self) -> None:
        self.broken = True
        self.seen: list[int] = []

    def process(self, event) -> ProcessorResult:
        self.seen.append(event.id)
        if self.broken and event.event_type == "bad":
            raise RuntimeError("boom")
        return ProcessorResult(processor_name=self.name, counts={event.event_type: 1})


@pytest.fixture
def ingest(pg_sessions):
    def _ingest(*types: str) -> list[int]:
        with pg_sessions() as db:
            service = EventIngestionService(db, user_id=1)
            ids = [service.ingest_one(EventCreate(event_type=t)).record.id for t in types]
            db.commit()
            return ids

    return _ingest


@pytest.fixture
def scalar(pg_engine):
    def _scalar(sql: str, **params):
        with pg_engine.begin() as conn:
            result = conn.execute(text(sql), params)
            return result.scalar() if result.returns_rows else None

    return _scalar


def _drain(worker: OutboxWorker, limit: int = 50) -> None:
    for _ in range(limit):
        if not worker.run_once():
            return
    raise AssertionError("outbox did not drain")


def test_event_and_outbox_row_commit_or_roll_back_together(pg_sessions, scalar) -> None:
    with pg_sessions() as db:
        EventIngestionService(db, user_id=1).ingest_one(EventCreate(event_type="t"))
        assert db.scalar(text("SELECT count(*) FROM event_outbox")) == 1
        db.rollback()
    assert scalar("SELECT count(*) FROM events") == scalar("SELECT count(*) FROM event_outbox") == 0


def test_processing_status_through_the_api(pg_client, pg_sessions) -> None:
    body = {"event_type": "order", "idempotency_key": "k"}
    created = pg_client.post("/api/v1/events", json=body, headers=OWNER).json()
    assert (created["processing_status"], created["processor_outputs"]) == ("pending", [])
    path = f"/api/v1/events/{created['id']}"
    assert pg_client.get(path, headers=OWNER).json()["processing_status"] == "pending"

    _drain(OutboxWorker(pg_sessions, build_default_processors(), FAST))

    detail = pg_client.get(path, headers=OWNER).json()
    assert detail["processing_status"] == "processed"
    assert [p["processor_name"] for p in detail["processor_outputs"]] == ["ingestion_counters"]
    replay = pg_client.post("/api/v1/events", json=body, headers=OWNER).json()
    assert (replay["deduplicated"], replay["processing_status"]) == (True, "processed")
    batch = pg_client.post("/api/v1/events/batch", json={"events": [body, {"event_type": "n"}]},
                           headers=OWNER).json()
    assert [i["processing_status"] for i in batch["items"]] == ["processed", "pending"]
    listed = pg_client.get("/api/v1/events", headers=OWNER).json()["items"]
    assert {i["event_type"]: i["processing_status"] for i in listed} == {
        "order": "processed", "n": "pending",
    }
    assert pg_client.get("/api/v1/metrics").json()["events_ingested_counter"] == 1


def test_failure_does_not_affect_other_events_in_the_batch(ingest, pg_sessions, scalar) -> None:
    good, bad, good2 = ingest("ok", "bad", "ok")
    worker = OutboxWorker(pg_sessions, [Faulty()], OutboxConfig(max_attempts=3))
    worker.run_once()
    with pg_sessions() as db:
        assert OutboxRepository(db).statuses([good, bad, good2]) == {
            good: "processed", bad: "pending", good2: "processed",
        }
        assert EventCounterRepository(db).total() == 2
    assert scalar("SELECT last_error FROM event_outbox") == "RuntimeError: boom"


def test_dead_letter_then_replay(ingest, pg_sessions, scalar, pg_client) -> None:
    (event_id,) = ingest("bad")
    processor = Faulty()
    worker = OutboxWorker(pg_sessions, [processor], FAST)
    _drain(worker)

    assert processor.seen == [event_id] * FAST.max_attempts
    detail = pg_client.get(f"/api/v1/events/{event_id}", headers=OWNER).json()
    assert detail["processing_status"] == "dead_lettered"
    with pg_sessions() as db:
        (letter,) = OutboxRepository(db).list_dead(limit=10)
        assert (letter.event_id, letter.attempts, letter.last_error) == (
            event_id, 3, "RuntimeError: boom",
        )

    processor.broken = False
    assert worker.run_once() == 0  # dead letters wait for a person
    with pg_sessions() as db:
        assert OutboxRepository(db).replay([event_id]) == 1
        db.commit()
    _drain(worker)
    assert scalar("SELECT count(*) FROM event_outbox") == 0
    assert scalar("SELECT processed FROM event_counters WHERE event_type = 'bad'") == 1


def test_claims_do_not_overlap_and_leases_expire(ingest, pg_sessions, scalar) -> None:
    ids = ingest(*["ok"] * 4)
    a, b = (OutboxWorker(pg_sessions, [], FAST) for _ in range(2))
    first = a.claim(retries=False, limit=2)
    second = b.claim(retries=False, limit=10)
    assert sorted(first.event_ids + second.event_ids) == ids
    assert not b.claim(retries=True, limit=10).event_ids  # leased, so not up for retry

    # Worker A dies: once its lease runs out its events are available again.
    scalar("UPDATE event_outbox SET available_at = now() WHERE lease_token = :t", t=first.token)
    assert b.claim(retries=True, limit=10).event_ids == first.event_ids


def test_worker_that_lost_its_lease_changes_nothing(ingest, pg_sessions, scalar) -> None:
    """A was only slow, not dead. B has taken over, so A's late results must be dropped."""
    ingest("ok", "bad")
    slow, fast = (OutboxWorker(pg_sessions, [Faulty()], FAST) for _ in range(2))
    stale = slow.claim(retries=False, limit=10)
    scalar("UPDATE event_outbox SET available_at = now()")
    current = fast.claim(retries=True, limit=10)
    assert current.event_ids == stale.event_ids

    slow.process(stale)
    assert scalar("SELECT count(*) FROM event_processor_results") == 0
    assert scalar("SELECT count(*) FROM event_counters") == 0
    assert scalar("SELECT count(*) FROM event_outbox WHERE lease_token = :t", t=current.token) == 2

    fast.process(current)
    slow.process(stale)
    assert scalar("SELECT processed FROM event_counters") == 1


def test_event_that_always_crashes_its_worker_is_dead_lettered(
    ingest, pg_sessions, scalar
) -> None:
    ingest("ok")
    worker = OutboxWorker(pg_sessions, [], FAST)
    for attempt in range(FAST.max_attempts):
        assert worker.claim(retries=attempt > 0, limit=1).event_ids  # then "crash"
        scalar("UPDATE event_outbox SET available_at = now()")
    assert worker.run_once() == 0
    assert "crashed" in scalar("SELECT last_error FROM event_outbox WHERE dead_at IS NOT NULL")


def test_unstorable_result_only_fails_its_own_event(ingest, pg_sessions, scalar) -> None:
    """JSON cannot hold NaN, so one insert fails and takes the shared transaction with it."""

    class BadOutput(BaseProcessor):
        name = "bad_output"

        def process(self, event) -> ProcessorResult:
            value = float("nan") if event.event_type == "bad" else 1
            return ProcessorResult(self.name, output={"v": value}, counts={event.event_type: 1})

    _, bad, _ = ingest("ok", "bad", "ok")
    _drain(OutboxWorker(pg_sessions, [BadOutput()], FAST))
    assert scalar("SELECT processed FROM event_counters WHERE event_type = 'ok'") == 2
    assert scalar("SELECT event_id FROM event_outbox WHERE dead_at IS NOT NULL") == bad
    assert scalar("SELECT count(*) FROM event_processor_results") == 2


def test_parallel_workers_process_each_event_once(ingest, pg_sessions, scalar) -> None:
    ingest(*["a", "b", "c"] * 200)
    seen: list[list[int]] = []

    def run() -> None:
        processor = Faulty()
        _drain(OutboxWorker(pg_sessions, [processor], OutboxConfig(batch_size=7)), limit=200)
        seen.append(processor.seen)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    processed = [i for s in seen for i in s]
    assert len(processed) == len(set(processed)) == 600
    assert scalar("SELECT sum(processed) FROM event_counters") == 600


def test_backoff_grows_is_jittered_and_capped() -> None:
    cfg = OutboxConfig(backoff_base_seconds=2, backoff_cap_seconds=300)
    for attempts, limit in ((1, 2), (2, 4), (5, 32), (20, 300)):
        delays = [backoff_delay(attempts, cfg) for _ in range(500)]
        assert 0 <= min(delays) and limit * 0.8 < max(delays) <= limit
        assert len(set(delays)) > 400


def test_retry_lookup_does_not_scan_the_backlog(pg_sessions, pg_engine) -> None:
    """It runs on every pass, so scanning would slow the worker most when it is furthest behind."""
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "WITH e AS (INSERT INTO events (event_type, payload, occurred_at, created_at) "
                "SELECT 't', '{}', now(), now() FROM generate_series(1, 5000) RETURNING id) "
                "INSERT INTO event_outbox (event_id) SELECT id FROM e"
            )
        )
        conn.execute(text("ANALYZE event_outbox"))

    plans: list[str] = []

    def explain(conn, cursor, statement, parameters, context, executemany):
        if "event_outbox" in statement:
            cursor.execute("EXPLAIN " + statement, parameters)
            plans.append("\n".join(row[0] for row in cursor.fetchall()))

    event.listen(pg_engine, "before_cursor_execute", explain)
    try:
        OutboxWorker(pg_sessions, [], OutboxConfig()).claim(retries=True, limit=1)
    finally:
        event.remove(pg_engine, "before_cursor_execute", explain)
    assert len(plans) == 2
    assert [p for p in plans if "Seq Scan on event_outbox" in p] == []
