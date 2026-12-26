from __future__ import annotations

from typing import Mapping

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models import EventCounter


class EventCounterRepository:
    """Processed events per type."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, counts: Mapping[str, int]) -> None:
        if not counts:
            return
        stmt = insert(EventCounter.__table__)
        stmt = stmt.on_conflict_do_update(
            index_elements=["event_type"],
            set_={"processed": EventCounter.processed + stmt.excluded.processed},
        )
        # Sorted, so workers updating the same rows cannot deadlock.
        self._session.execute(
            stmt, [{"event_type": t, "processed": n} for t, n in sorted(counts.items())]
        )

    def total(self) -> int:
        return int(self._session.scalar(select(func.sum(EventCounter.processed))) or 0)
