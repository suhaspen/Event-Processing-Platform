from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Optional, Sequence

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import EventRecord
from app.processing.event_normalizer import EventNormalizer
from app.repositories.event_repository import EventRepository, NewEvent
from app.repositories.outbox_repository import OutboxRepository
from app.schemas.events import EventBatchCreate, EventCreate
from app.services.analytics_service import AnalyticsService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IngestResult:
    """Outcome of ingesting one event (single or batch item)."""

    record: EventRecord
    newly_created: bool


class EventIngestionService:
    """
    Core ingestion pipeline (explicit order):

    1. Validate + normalize inbound payload (Pydantic + ``EventNormalizer``).
    2. Insert the event. If its ``idempotency_key`` is already stored, return that event.
    3. Queue each new event in the outbox, in the same transaction, so an event is never
       stored without being queued or queued without being stored.
    4. The caller commits, then calls ``refresh_analytics`` to drop stale cached aggregates.

    Processors run later, in ``app.workers.outbox``.
    """

    def __init__(
        self,
        session: Session,
        *,
        user_id: Optional[int],
        analytics: Optional[AnalyticsService] = None,
    ) -> None:
        self._repo = EventRepository(session)
        self._outbox = OutboxRepository(session)
        self._user_id = user_id
        self._analytics = analytics

    def ingest_one(self, data: EventCreate) -> IngestResult:
        event_type, source, payload, occurred_at = EventNormalizer.normalize(data)

        row, created = self._repo.insert(
            event_type=event_type,
            source=source,
            payload=payload,
            occurred_at=occurred_at,
            user_id=self._user_id,
            idempotency_key=data.idempotency_key,
        )
        if created:
            self._outbox.enqueue([row.id])
        else:
            logger.info(
                "idempotent replay event_id=%s key=%s",
                row.id,
                data.idempotency_key,
                extra={"component": "ingestion", "deduplicated": True},
            )

        return IngestResult(record=row, newly_created=created)

    def ingest_batch(self, batch: EventBatchCreate) -> List[IngestResult]:
        rows = []
        for item in batch.events:
            event_type, source, payload, occurred_at = EventNormalizer.normalize(item)
            rows.append(NewEvent(event_type, source, payload, occurred_at, item.idempotency_key))

        results = [
            IngestResult(record=row, newly_created=created)
            for row, created in self._repo.insert_batch(rows, user_id=self._user_id)
        ]
        self._outbox.enqueue([r.record.id for r in results if r.newly_created])
        return results

    def refresh_analytics(self, results: Sequence[IngestResult]) -> None:
        """
        Drop this user's cached aggregates if any result is a new event.

        Call only after the transaction commits. Earlier, a concurrent read could re-cache
        the old totals, or a worker could pre-warm the cache without the new rows.
        Never raises: the events are already stored, and the cache expires by itself.

        With Celery, ingests within ``analytics_refresh_delay_seconds`` share one refresh.
        """
        if self._analytics is None or not any(r.newly_created for r in results):
            return
        settings = get_settings()
        if not settings.celery_broker_url:
            self._analytics.invalidate_cache()
            return
        if not self._analytics.begin_refresh():
            return  # one is already scheduled, and will see these events
        import app.workers.celery_app  # noqa: F401  # registers default Celery app
        from app.workers.tasks import post_ingestion_analytics_task

        try:
            # No publish retries: they would hold the request open while the broker is down.
            post_ingestion_analytics_task.apply_async(
                (self._user_id,),
                countdown=settings.analytics_refresh_delay_seconds,
                retry=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("enqueue failed, invalidating inline: %s", exc)
            self._analytics.end_refresh()
            self._analytics.invalidate_cache()
