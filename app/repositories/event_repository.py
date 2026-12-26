from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from sqlalchemy import func, literal_column, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import IDEMPOTENCY_USER_SCOPE_SENTINEL, EventRecord


@dataclass(frozen=True)
class NewEvent:
    """A normalized event that has not been stored yet."""

    event_type: str
    source: Optional[str]
    payload: dict
    occurred_at: datetime
    idempotency_key: Optional[str] = None


class EventRepository:
    """PostgreSQL-backed access for event records."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def find_by_idempotency(
        self,
        *,
        user_id: Optional[int],
        idempotency_key: str,
    ) -> Optional[EventRecord]:
        q = select(EventRecord).where(EventRecord.idempotency_key == idempotency_key)
        if user_id is not None:
            q = q.where(EventRecord.user_id == user_id)
        else:
            q = q.where(EventRecord.user_id.is_(None))
        return self._session.scalars(q).first()

    def insert(
        self,
        *,
        event_type: str,
        source: Optional[str],
        payload: dict,
        occurred_at: datetime,
        user_id: Optional[int],
        idempotency_key: Optional[str] = None,
    ) -> Tuple[EventRecord, bool]:
        """
        Persist a new event.

        When ``idempotency_key`` is set, uses a savepoint + flush so a uniqueness violation
        yields the existing row (``created`` False) without aborting the outer transaction.

        Returns:
            (row, created) — ``created`` is False when this is a duplicate idempotency key.
        """
        row = EventRecord(
            event_type=event_type,
            source=source,
            payload=payload,
            occurred_at=occurred_at,
            user_id=user_id,
            idempotency_key=idempotency_key,
        )

        if not idempotency_key:
            self._session.add(row)
            self._session.flush()
            return row, True

        try:
            with self._session.begin_nested():
                self._session.add(row)
                self._session.flush()
        except IntegrityError:
            # Savepoint rolled back; ``row`` may no longer be attached — do not expunge.
            existing = self.find_by_idempotency(
                user_id=user_id,
                idempotency_key=idempotency_key,
            )
            if existing is None:
                raise
            return existing, False

        return row, True

    def insert_batch(
        self, rows: Sequence[NewEvent], *, user_id: Optional[int]
    ) -> List[Tuple[EventRecord, bool]]:
        """
        Persist many events for one user; returns ``(row, created)`` in input order.

        On PostgreSQL this takes at most three statements, whatever the batch size, and the
        returned rows are detached: reading them after commit does not query again.
        """
        if self._session.get_bind().dialect.name != "postgresql":
            return [self.insert(**vars(r), user_id=user_id) for r in rows]

        # The first event with a given key is the one stored; later ones are duplicates.
        first_index: Dict[str, int] = {}
        for i, r in enumerate(rows):
            if r.idempotency_key:
                first_index.setdefault(r.idempotency_key, i)
        candidates = [
            i for i, r in enumerate(rows)
            if not r.idempotency_key or first_index[r.idempotency_key] == i
        ]

        # Reserve ids up front. RETURNING gives only the inserted rows, in no documented
        # order, so events without a key could not otherwise be matched to their row.
        ids = self._session.scalars(
            text(
                "SELECT nextval(pg_get_serial_sequence('events', 'id')::regclass) "
                "FROM generate_series(1, :n)"
            ),
            {"n": len(candidates)},
        ).all()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        new = {
            i: EventRecord(id=id_, **vars(rows[i]), user_id=user_id, created_at=now)
            for i, id_ in zip(candidates, sorted(ids))
        }

        # Every transaction inserts keys in the same order. Otherwise two batches sharing
        # keys can each hold one the other is waiting for, and deadlock.
        in_lock_order = sorted(new.values(), key=lambda e: e.idempotency_key or "")
        stmt = (
            insert(EventRecord.__table__)
            .on_conflict_do_nothing(
                index_elements=[
                    func.coalesce(
                        EventRecord.user_id, literal_column(str(IDEMPOTENCY_USER_SCOPE_SENTINEL))
                    ),
                    EventRecord.idempotency_key,
                ],
                index_where=EventRecord.idempotency_key.is_not(None),
            )
            .returning(EventRecord.__table__.c.id)
        )
        columns = [c.name for c in EventRecord.__table__.columns]
        inserted = set(
            self._session.scalars(
                stmt, [{c: getattr(e, c) for c in columns} for e in in_lock_order]
            )
        )

        by_key = {e.idempotency_key: e for e in new.values() if e.id in inserted}
        lost = [k for k in first_index if k not in by_key]
        if lost:
            # A new statement sees rows committed by whichever transaction won the key.
            for e in self._session.scalars(
                select(EventRecord).where(
                    EventRecord.user_id == user_id, EventRecord.idempotency_key.in_(lost)
                )
            ):
                self._session.expunge(e)
                by_key[e.idempotency_key] = e

        out: List[Tuple[EventRecord, bool]] = []
        for i, r in enumerate(rows):
            if i in new and new[i].id in inserted:
                out.append((new[i], True))
            else:
                out.append((by_key[r.idempotency_key], False))
        return out

    def get_by_id(self, event_id: int, *, user_id: int) -> Optional[EventRecord]:
        """Return the event only if ``user_id`` owns it."""
        return self._session.scalars(
            select(EventRecord).where(
                EventRecord.id == event_id, EventRecord.user_id == user_id
            )
        ).one_or_none()

    def list_events(
        self,
        *,
        user_id: int,
        event_type: Optional[str] = None,
        source: Optional[str] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[EventRecord], int]:
        base = select(EventRecord)
        count_base = select(func.count()).select_from(EventRecord)
        filters = [EventRecord.user_id == user_id]
        if event_type:
            filters.append(EventRecord.event_type == event_type)
        if source:
            filters.append(EventRecord.source == source)
        if since:
            filters.append(EventRecord.occurred_at >= since)
        if until:
            filters.append(EventRecord.occurred_at <= until)
        for f in filters:
            base = base.where(f)
            count_base = count_base.where(f)
        total = int(self._session.scalar(count_base) or 0)
        stmt = (
            base.order_by(EventRecord.occurred_at.desc())
            .offset(offset)
            .limit(limit)
        )
        items = list(self._session.scalars(stmt).all())
        return items, total

    def count_since(self, since: datetime, *, user_id: int) -> int:
        q = select(func.count()).select_from(EventRecord).where(
            EventRecord.user_id == user_id, EventRecord.occurred_at >= since
        )
        return int(self._session.scalar(q) or 0)

    def aggregate_counts_by_type(
        self, since: datetime, *, user_id: int
    ) -> List[Tuple[str, int]]:
        stmt = (
            select(EventRecord.event_type, func.count(EventRecord.id))
            .where(EventRecord.user_id == user_id, EventRecord.occurred_at >= since)
            .group_by(EventRecord.event_type)
            .order_by(func.count(EventRecord.id).desc())
        )
        return list(self._session.execute(stmt).all())

    def count_all(self) -> int:
        """Events across all users; for operational metrics only."""
        q = select(func.count()).select_from(EventRecord)
        return int(self._session.scalar(q) or 0)
