from __future__ import annotations

import secrets
from typing import Iterator

from fastapi import APIRouter, HTTPException, Request, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric

from app.api.deps import DBSessionDep
from app.core.config import get_settings
from app.repositories.event_counter_repository import EventCounterRepository
from app.repositories.outbox_repository import OutboxRepository

router = APIRouter(tags=["system"])


class _OutboxCollector:
    """
    Outbox state, read from the database on each scrape.

    Exported by the API rather than the workers, so a growing backlog is still visible when
    every worker is down, and totals do not reset when one restarts.
    """

    def __init__(self, db) -> None:
        self._db = db

    def collect(self) -> Iterator[Metric]:
        s = OutboxRepository(self._db).stats()
        for name, text, value in (
            ("outbox_pending_events", "Events waiting for or undergoing processing", s.pending),
            ("outbox_oldest_pending_age_seconds", "Time since the oldest was queued", s.oldest_age),
            ("outbox_dead_letter_events", "Events that ran out of attempts", s.dead),
        ):
            yield GaugeMetricFamily(name, text, value=value)
        events = CounterMetricFamily(
            "outbox_events",
            "What happened to claimed events. lease_expired: the worker holding it crashed "
            "or was too slow, and it was claimed again.",
            labels=["outcome"],
        )
        events.add_metric(["processed"], EventCounterRepository(self._db).total())
        for outcome, total in OutboxRepository(self._db).outcomes().items():
            events.add_metric([outcome], total)
        yield events


@router.get("/metrics", include_in_schema=False)
def prometheus_metrics(request: Request, db: DBSessionDep) -> Response:
    token = get_settings().metrics_token
    if token:
        given = request.headers.get("Authorization", "")
        if not secrets.compare_digest(given.encode(), f"Bearer {token}".encode()):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid metrics token")
    outbox = CollectorRegistry()
    outbox.register(_OutboxCollector(db))
    return Response(generate_latest(REGISTRY) + generate_latest(outbox),
                    media_type=CONTENT_TYPE_LATEST)
