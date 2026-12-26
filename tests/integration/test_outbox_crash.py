"""Kill real worker processes while they work, then account for every event."""
from __future__ import annotations

import os
import random
import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import text

from app.schemas.events import EventBatchCreate
from app.services.event_ingestion_service import EventIngestionService
from tests.integration.crash_worker import CONFIG

REPO = Path(__file__).resolve().parents[2]
WORKERS = 4
KILLS = 25
EVENTS = {"ok": 2400, "flaky": 570, "poison": 20, "killer": 3}


def _spawn(pg_url: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "tests.integration.crash_worker", pg_url],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_every_event_is_processed_once_or_dead_lettered(pg_sessions, pg_engine, pg_url) -> None:
    types = [t for t, n in EVENTS.items() for _ in range(n)]
    random.Random(1).shuffle(types)
    # Ingest in the background of the kills, one committed batch at a time.
    batches = [types[i : i + 100] for i in range(0, len(types), 100)]

    def ingest(batch: list[str]) -> None:
        with pg_sessions() as db:
            EventIngestionService(db, user_id=1).ingest_batch(
                EventBatchCreate(events=[{"event_type": t} for t in batch])
            )
            db.commit()

    def pending() -> int:
        with pg_engine.connect() as conn:
            return conn.execute(
                text("SELECT count(*) FROM event_outbox WHERE dead_at IS NULL")
            ).scalar_one()

    kills = 0  # by this test
    crashes = 0  # by "killer" events
    workers = [_spawn(pg_url) for _ in range(WORKERS)]
    killed: set[int] = set()
    deadline = time.monotonic() + 90
    try:
        while batches or pending():
            assert time.monotonic() < deadline, f"{pending()} events still pending"
            if batches:
                ingest(batches.pop())
            time.sleep(0.15)
            if kills < KILLS:
                victim = random.choice(workers)
                if victim.poll() is None:
                    victim.kill()
                    killed.add(victim.pid)
                    kills += 1
            for i, w in enumerate(workers):
                if w.poll() is not None:
                    crashes += w.pid not in killed
                    workers[i] = _spawn(pg_url)
    finally:
        for w in workers:
            w.kill()
            w.wait()

    with pg_engine.connect() as conn:
        def rows(sql: str) -> dict:
            return dict(conn.execute(text(sql)).tuples().all())

        dead = rows(
            "SELECT e.event_type, count(*) FROM event_outbox o JOIN events e ON e.id = o.event_id "
            "GROUP BY 1"
        )
        results = rows(
            "SELECT processor_name, count(*) FROM event_processor_results GROUP BY 1"
        )
        interrupted = conn.execute(
            text("SELECT count(*) FROM event_outbox WHERE last_error LIKE 'worker crashed%'")
        ).scalar_one()
        counters = rows("SELECT event_type, processed FROM event_counters")
        outcomes = rows("SELECT outcome, total FROM outbox_outcomes")
        total = conn.execute(text("SELECT count(*) FROM events")).scalar_one()

    print(f"kills={kills} crashes={crashes} events={total} dead={dead} counters={counters}")
    assert kills >= 20
    assert crashes >= EVENTS["killer"]
    assert total == sum(EVENTS.values())
    # Nothing lost: only events that can never succeed are dead-lettered.
    assert dead == {"poison": EVENTS["poison"], "killer": EVENTS["killer"]}
    assert interrupted == EVENTS["killer"]
    # Nothing repeated: counters would exceed these if any effect were applied twice.
    assert counters == {"ok": EVENTS["ok"], "flaky": EVENTS["flaky"]}
    processed = EVENTS["ok"] + EVENTS["flaky"]
    assert results == {"ingestion_counters": processed, "hostile": processed}
    # Monitoring totals survive the crashes too.
    assert outcomes["dead_lettered"] == EVENTS["poison"] + EVENTS["killer"]
    # Every attempt but the first starts from an expired lease or a recorded retry.
    assert outcomes["lease_expired"] >= EVENTS["killer"] * (CONFIG.max_attempts - 1)
    assert outcomes["retried"] >= EVENTS["poison"]
