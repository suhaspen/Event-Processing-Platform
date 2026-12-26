from __future__ import annotations

import logging
from datetime import datetime
from typing import List, Sequence

from fastapi import APIRouter, Depends, HTTPException, Security, status

from app.api.deps import (
    APIKeyHeaderDep,
    DBSessionDep,
    get_analytics_service,
    get_current_api_user,
    rate_limiter,
)
from app.db.models import EventProcessorResult
from app.models.user import User
from app.processing.event_normalizer import to_naive_utc
from app.repositories.event_repository import EventRepository
from app.repositories.outbox_repository import OutboxRepository
from app.repositories.processor_result_repository import ProcessorResultRepository
from app.schemas.events import (
    EventBatchCreate,
    EventBatchOut,
    EventCreate,
    EventListResponse,
    EventOut,
    ProcessorOutputOut,
)
from app.services.analytics_service import AnalyticsService
from app.services.event_ingestion_service import EventIngestionService, IngestResult

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/events", tags=["events"])


def _event_to_out(
    row,
    *,
    processing_status: str,
    deduplicated: bool = False,
    outputs: Sequence[EventProcessorResult] = (),
) -> EventOut:
    return EventOut.model_validate(row).model_copy(
        update={
            "deduplicated": deduplicated,
            "processing_status": processing_status,
            "processor_outputs": [
                ProcessorOutputOut(
                    processor_name=r.processor_name,
                    skipped=r.skipped,
                    output=r.output_json,
                    message=r.message,
                    created_at=r.created_at,
                )
                for r in outputs
            ],
        },
    )


def _ingest_statuses(db, results: Sequence[IngestResult]) -> dict[int, str]:
    """New events are pending by definition; only duplicates need a lookup."""
    status = {r.record.id: "pending" for r in results if r.newly_created}
    known = {r.record.id for r in results} - set(status)
    if known:
        status.update(OutboxRepository(db).statuses(list(known)))
    return status


@router.post(
    "",
    response_model=EventOut,
    dependencies=[Depends(rate_limiter)],
)
def ingest_event(
    body: EventCreate,
    db: DBSessionDep,
    api_key: str = Security(APIKeyHeaderDep),
    user: User = Depends(get_current_api_user),
    analytics: AnalyticsService = Depends(get_analytics_service),
) -> EventOut:
    service = EventIngestionService(
        db,
        user_id=user.id,
        analytics=analytics,
    )
    result = service.ingest_one(body)
    row = result.record
    db.commit()
    service.refresh_analytics([result])
    db.refresh(row)
    logger.info(
        "ingested event id=%s type=%s user_id=%s created=%s",
        row.id,
        row.event_type,
        user.id,
        result.newly_created,
    )
    return _event_to_out(
        row,
        processing_status=_ingest_statuses(db, [result])[row.id],
        deduplicated=not result.newly_created,
    )


@router.post(
    "/batch",
    response_model=EventBatchOut,
    dependencies=[Depends(rate_limiter)],
)
def ingest_events_batch(
    body: EventBatchCreate,
    db: DBSessionDep,
    api_key: str = Security(APIKeyHeaderDep),
    user: User = Depends(get_current_api_user),
    analytics: AnalyticsService = Depends(get_analytics_service),
) -> EventBatchOut:
    service = EventIngestionService(
        db,
        user_id=user.id,
        analytics=analytics,
    )
    results = service.ingest_batch(body)
    db.commit()
    service.refresh_analytics(results)
    created = sum(1 for r in results if r.newly_created)
    deduped = sum(1 for r in results if not r.newly_created)
    statuses = _ingest_statuses(db, results)
    out_items: List[EventOut] = []
    for ir in results:
        out_items.append(
            _event_to_out(
                ir.record,
                processing_status=statuses[ir.record.id],
                deduplicated=not ir.newly_created,
            )
        )
    logger.info(
        "ingested batch count=%s created=%s deduplicated=%s user_id=%s",
        len(results),
        created,
        deduped,
        user.id,
    )
    return EventBatchOut(
        items=out_items,
        count=len(results),
        created_count=created,
        deduplicated_count=deduped,
    )


@router.get(
    "/{event_id}",
    response_model=EventOut,
    dependencies=[Depends(rate_limiter)],
)
def get_event(
    event_id: int,
    db: DBSessionDep,
    api_key: str = Security(APIKeyHeaderDep),
    user: User = Depends(get_current_api_user),
) -> EventOut:
    repo = EventRepository(db)
    row = repo.get_by_id(event_id, user_id=user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found",
        )
    return _event_to_out(
        row,
        processing_status=OutboxRepository(db).statuses([row.id])[row.id],
        outputs=ProcessorResultRepository(db).list_for_event(row.id),
    )


@router.get(
    "",
    response_model=EventListResponse,
    dependencies=[Depends(rate_limiter)],
)
def list_events(
    db: DBSessionDep,
    api_key: str = Security(APIKeyHeaderDep),
    user: User = Depends(get_current_api_user),
    event_type: str | None = None,
    source: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> EventListResponse:
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    repo = EventRepository(db)
    items, total = repo.list_events(
        user_id=user.id,
        event_type=event_type,
        source=source,
        since=to_naive_utc(since) if since else None,
        until=to_naive_utc(until) if until else None,
        limit=limit,
        offset=offset,
    )
    statuses = OutboxRepository(db).statuses([i.id for i in items])
    return EventListResponse(
        items=[_event_to_out(i, processing_status=statuses[i.id]) for i in items],
        total=total,
        limit=limit,
        offset=offset,
    )
