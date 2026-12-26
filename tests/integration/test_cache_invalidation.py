"""Analytics cache behaviour against real Redis and Postgres."""
from __future__ import annotations

import time

import pytest
from celery import Celery
from sqlalchemy import text

from app.core.config import get_settings
from app.services.analytics_service import AnalyticsService

OWNER = {"X-API-Key": "tester-key"}
OTHER = {"X-API-Key": "other-key"}


def _summary(client, headers) -> dict:
    return client.get("/api/v1/analytics/summary", headers=headers).json()


def _event(key: str | None = None) -> dict:
    return {"event_type": "t", "idempotency_key": key}


@pytest.fixture
def invalidations(monkeypatch, pg_engine) -> list[int]:
    """Record, per invalidation, how many events another connection can see."""
    seen: list[int] = []
    original = AnalyticsService.invalidate_cache

    def spy(self) -> None:
        with pg_engine.connect() as conn:
            seen.append(conn.execute(text("SELECT count(*) FROM events")).scalar_one())
        original(self)

    monkeypatch.setattr(AnalyticsService, "invalidate_cache", spy)
    return seen


def test_cached_summary_is_not_shared_between_users(pg_client) -> None:
    pg_client.post("/api/v1/events", json=_event(), headers=OWNER)
    assert _summary(pg_client, OWNER)["total_events"] == 1
    assert _summary(pg_client, OWNER)["cached"] is True

    other = _summary(pg_client, OTHER)
    assert (other["total_events"], other["cached"]) == (0, False)


def test_ingest_only_invalidates_the_owner(pg_client) -> None:
    _summary(pg_client, OWNER)
    _summary(pg_client, OTHER)
    pg_client.post("/api/v1/events", json=_event(), headers=OWNER)

    assert _summary(pg_client, OWNER)["total_events"] == 1
    assert _summary(pg_client, OTHER)["cached"] is True


@pytest.mark.parametrize(
    ("keys", "expected_invalidations"),
    [
        (["new-1", "new-2", "seen"], 1),  # ends in a duplicate
        (["seen", "new-1"], 1),
        (["new-1", "new-2"], 1),
        (["seen", "seen"], 0),  # nothing created
    ],
)
def test_batch_invalidates_once_if_anything_was_created(
    pg_client, invalidations, keys, expected_invalidations
) -> None:
    pg_client.post("/api/v1/events", json=_event("seen"), headers=OWNER)
    invalidations.clear()

    body = {"events": [_event(k) for k in keys]}
    assert pg_client.post("/api/v1/events/batch", json=body, headers=OWNER).status_code == 200
    assert len(invalidations) == expected_invalidations


def test_invalidation_happens_after_commit(pg_client, invalidations) -> None:
    pg_client.post("/api/v1/events", json=_event(), headers=OWNER)
    pg_client.post("/api/v1/events/batch", json={"events": [_event(), _event()]}, headers=OWNER)
    # A count of 0 (or 1) here means the cache was cleared before the rows were visible,
    # so a concurrent read could re-cache the old total.
    assert invalidations == [1, 3]


def test_celery_enqueue_happens_after_commit(pg_client, pg_engine, monkeypatch) -> None:
    import app.workers.celery_app  # noqa: F401  - binds the task to the real Celery app
    from app.workers.tasks import post_ingestion_analytics_task

    seen: list[tuple[int, tuple]] = []

    def fake_apply_async(args, **options) -> None:
        with pg_engine.connect() as conn:
            seen.append((conn.execute(text("SELECT count(*) FROM events")).scalar_one(), args))

    monkeypatch.setattr(post_ingestion_analytics_task, "apply_async", fake_apply_async)
    monkeypatch.setattr(get_settings(), "celery_broker_url", "redis://unused")
    pg_client.post("/api/v1/events", json=_event(), headers=OWNER)
    assert seen == [(1, (1,))]  # one visible event, task scoped to user 1


def test_broker_failure_after_commit_falls_back_to_inline(
    pg_client, invalidations, monkeypatch
) -> None:
    """The event is already stored, so a dead broker must not cause a 500 or a long stall."""
    from app.workers.celery_app import celery_app
    from app.workers.tasks import post_ingestion_analytics_task

    # Port 1 refuses connections, so this exercises the real client, not a mock.
    # It must not become the current app, or the patch below lands on its copy of the task.
    dead = Celery(
        "dead",
        broker="redis://127.0.0.1:1/0",
        backend="redis://127.0.0.1:1/0",
        set_as_current=False,
    )
    dead.conf.broker_transport_options = celery_app.conf.broker_transport_options

    @dead.task(name="dead", ignore_result=post_ingestion_analytics_task.ignore_result)
    def task(user_id: int) -> None: ...

    monkeypatch.setattr(post_ingestion_analytics_task, "apply_async", task.apply_async)
    monkeypatch.setattr(get_settings(), "celery_broker_url", "redis://unused")
    start = time.monotonic()
    r = pg_client.post("/api/v1/events", json=_event(), headers=OWNER)
    assert r.status_code == 200
    assert invalidations == [1]
    assert time.monotonic() - start < 1


def test_ingests_share_one_scheduled_refresh(pg_client, redis_client, monkeypatch) -> None:
    from app.services import analytics_service, redis_client as redis_module
    import app.db.session as db_session
    import app.workers.celery_app  # noqa: F401  - binds the task to the real Celery app
    from app.workers.tasks import post_ingestion_analytics_task

    scheduled: list[int] = []
    monkeypatch.setattr(
        post_ingestion_analytics_task,
        "apply_async",
        lambda args, **options: scheduled.append(args[0]),
    )
    monkeypatch.setattr(get_settings(), "celery_broker_url", "redis://unused")

    for _ in range(5):
        pg_client.post("/api/v1/events", json=_event(), headers=OWNER)
    pg_client.post("/api/v1/events", json=_event(), headers=OTHER)
    assert scheduled == [1, 2]  # one per user, not one per event

    # Once the refresh starts, it may miss later events, so they must schedule another.
    monkeypatch.setattr(redis_module, "get_redis_client", lambda: redis_client)
    get_db = next(d for d in pg_client.app.dependency_overrides if d.__name__ == "get_db")
    sessions = pg_client.app.dependency_overrides[get_db]
    monkeypatch.setattr(db_session, "SessionLocal", lambda: next(sessions()))
    analytics_service.run_post_ingestion_analytics_maintenance(1)
    assert _summary(pg_client, OWNER) | {"cached": True, "total_events": 5} == _summary(
        pg_client, OWNER
    )
    pg_client.post("/api/v1/events", json=_event(), headers=OWNER)
    assert scheduled == [1, 2, 1]
