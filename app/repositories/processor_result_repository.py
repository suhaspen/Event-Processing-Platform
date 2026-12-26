from __future__ import annotations

from typing import List

from sqlalchemy.orm import Session

from app.db.models import EventProcessorResult


class ProcessorResultRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def list_for_event(self, event_id: int) -> List[EventProcessorResult]:
        return (
            self._session.query(EventProcessorResult)
            .filter(EventProcessorResult.event_id == event_id)
            .order_by(EventProcessorResult.id.asc())
            .all()
        )
