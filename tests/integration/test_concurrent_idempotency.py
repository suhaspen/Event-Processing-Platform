"""Duplicate keys sent at the same instant over separate PostgreSQL connections."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import text

from app.repositories.event_repository import EventRepository
from app.processing.event_normalizer import EventNormalizer
from app.schemas.events import EventCreate

THREADS = 40
KEYS = 10


def _race(pg_sessions, user_ids: list[int]) -> dict[str, list[tuple[int, int, bool]]]:
    """All threads insert each key together. Returns key -> [(user, row id, created)]."""
    barrier = threading.Barrier(THREADS, timeout=30)

    def worker(n: int) -> list[tuple[str, int, int, bool]]:
        user_id = user_ids[n % len(user_ids)]
        out = []
        for k in range(KEYS):
            key = f"race-{k}"
            event_type, source, payload, occurred_at = EventNormalizer.normalize(
                EventCreate(event_type="race", payload={"thread": n})
            )
            with pg_sessions() as db:
                db.execute(text("SELECT 1"))  # hold a connection before the start line
                barrier.wait()
                row, created = EventRepository(db).insert(
                    event_type=event_type,
                    source=source,
                    payload=payload,
                    occurred_at=occurred_at,
                    user_id=user_id,
                    idempotency_key=key,
                )
                row_id = row.id
                db.commit()
            out.append((key, user_id, row_id, created))
        return out

    results: dict[str, list[tuple[int, int, bool]]] = {}
    with ThreadPoolExecutor(THREADS) as pool:
        for rows in pool.map(worker, range(THREADS)):
            for key, user_id, row_id, created in rows:
                results.setdefault(key, []).append((user_id, row_id, created))
    return results


def _row_count(pg_engine) -> int:
    with pg_engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM events")).scalar_one()


def test_simultaneous_duplicates_create_one_row(pg_sessions, pg_engine) -> None:
    results = _race(pg_sessions, user_ids=[1])
    assert len(results) == KEYS
    for answers in results.values():
        assert len(answers) == THREADS
        assert len({row_id for _, row_id, _ in answers}) == 1
        assert sum(created for _, _, created in answers) == 1
    assert _row_count(pg_engine) == KEYS


def test_same_key_from_two_users_creates_one_row_each(pg_sessions, pg_engine) -> None:
    results = _race(pg_sessions, user_ids=[1, 2])
    for answers in results.values():
        for user in (1, 2):
            mine = [a for a in answers if a[0] == user]
            assert len({row_id for _, row_id, _ in mine}) == 1
            assert sum(created for _, _, created in mine) == 1
    assert _row_count(pg_engine) == 2 * KEYS
