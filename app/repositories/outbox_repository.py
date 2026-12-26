from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence

from sqlalchemy import insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.db.models import EventOutbox, OutboxOutcome


@dataclass(frozen=True)
class Claim:
    """Events leased to one worker. Only the holder of ``token`` may finish them."""

    token: str
    event_ids: List[int]
    # How many of them another worker had leased and never finished
    lease_expired: int = 0


@dataclass(frozen=True)
class OutboxStats:
    pending: int
    oldest_age: float
    dead: int


@dataclass(frozen=True)
class DeadLetter:
    event_id: int
    user_id: Optional[int]
    event_type: str
    attempts: int
    last_error: Optional[str]


# All times come from the database clock, so workers with skewed clocks still agree.
_DUE = "dead_at IS NULL AND available_at <= now()"


class OutboxRepository:
    """
    Queue of events awaiting processing. A missing row means the event was processed.

    ``available_at`` is when a row may next be claimed: at once for a new event, after the
    backoff for a failed one, or when the lease runs out for one a worker is holding.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def enqueue(self, event_ids: Sequence[int]) -> None:
        """Queue events. Must run in the transaction that inserts them."""
        if event_ids:
            self._session.execute(
                insert(EventOutbox.__table__), [{"event_id": i} for i in event_ids]
            )

    def statuses(self, event_ids: Sequence[int]) -> Dict[int, str]:
        status = {i: "processed" for i in event_ids}
        rows = self._session.execute(
            select(EventOutbox.event_id, EventOutbox.dead_at).where(
                EventOutbox.event_id.in_(list(status))
            )
        )
        for event_id, dead_at in rows:
            status[event_id] = "pending" if dead_at is None else "dead_lettered"
        return status

    def count_outcomes(self, counts: Mapping[str, int]) -> None:
        """Add to the totals. Sorted, so workers updating the same rows cannot deadlock."""
        rows = [{"outcome": o, "total": n} for o, n in sorted(counts.items()) if n]
        if not rows:
            return
        stmt = pg_insert(OutboxOutcome.__table__)
        self._session.execute(
            stmt.on_conflict_do_update(
                index_elements=["outcome"],
                set_={"total": OutboxOutcome.total + stmt.excluded.total},
            ),
            rows,
        )

    def outcomes(self) -> Dict[str, int]:
        found = dict(self._session.execute(select(OutboxOutcome.outcome, OutboxOutcome.total)).all())
        return {o: found.get(o, 0) for o in ("retried", "lease_expired", "dead_lettered")}

    def stats(self) -> OutboxStats:
        row = self._session.execute(
            text(
                "SELECT count(*) FILTER (WHERE dead_at IS NULL), "
                "coalesce(extract(epoch FROM now() - min(created_at) "
                "FILTER (WHERE dead_at IS NULL)), 0)::float8, "
                "count(*) FILTER (WHERE dead_at IS NOT NULL) FROM event_outbox"
            )
        ).one()
        return OutboxStats(*row)

    def claim(self, *, limit: int, lease_seconds: float, retries: bool) -> Claim:
        """
        Lease due rows. ``attempts`` rises here rather than on failure, so an event that
        kills its worker is still counted.

        ``retries`` selects rows tried before; new and retried rows are never mixed.
        """
        token = uuid.uuid4().hex
        rows = self._session.execute(
            text(
                f"""
                WITH due AS (
                    SELECT event_id, lease_token FROM event_outbox
                    WHERE {_DUE} AND (attempts > 0) = :retries
                    ORDER BY available_at
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE event_outbox o
                SET attempts = attempts + 1,
                    lease_token = :token,
                    available_at = now() + make_interval(secs => :lease)
                FROM due WHERE o.event_id = due.event_id
                RETURNING o.event_id, due.lease_token IS NOT NULL
                """
            ),
            {"retries": retries, "limit": limit, "token": token, "lease": lease_seconds},
        ).all()
        return Claim(token, sorted(i for i, _ in rows), sum(expired for _, expired in rows))

    def bury_exhausted(self, *, max_attempts: int) -> int:
        """Dead-letter rows whose last allowed attempt ended without a report (a crash)."""
        return self._session.execute(
            text(
                f"""
                UPDATE event_outbox SET dead_at = now(), lease_token = NULL,
                    last_error = 'worker crashed or lease expired'
                WHERE event_id IN (
                    SELECT event_id FROM event_outbox
                    WHERE {_DUE} AND attempts >= :max FOR UPDATE SKIP LOCKED
                )
                """
            ),
            {"max": max_attempts},
        ).rowcount

    def lock_claimed(self, claim: Claim) -> Dict[int, int]:
        """
        Lock the rows this claim still owns; returns event id -> attempts.

        Rows re-leased after this claim expired carry another token and are left out.
        While locked, the rest cannot be claimed (``SKIP LOCKED``).
        """
        rows = self._session.execute(
            text(
                "SELECT event_id, attempts FROM event_outbox "
                "WHERE event_id = ANY(:ids) AND lease_token = :token "
                "ORDER BY event_id FOR UPDATE"
            ),
            {"ids": claim.event_ids, "token": claim.token},
        )
        return {event_id: attempts for event_id, attempts in rows}

    def delete(self, event_ids: Sequence[int]) -> None:
        self._session.execute(
            text("DELETE FROM event_outbox WHERE event_id = ANY(:ids)"), {"ids": list(event_ids)}
        )

    def retry_later(self, event_id: int, *, delay_seconds: float, error: str) -> None:
        self._session.execute(
            text(
                "UPDATE event_outbox SET lease_token = NULL, last_error = :error, "
                "available_at = now() + make_interval(secs => :delay) WHERE event_id = :id"
            ),
            {"id": event_id, "delay": delay_seconds, "error": error[:512]},
        )

    def bury(self, event_id: int, *, error: str) -> None:
        self._session.execute(
            text(
                "UPDATE event_outbox SET lease_token = NULL, last_error = :error, "
                "dead_at = now() WHERE event_id = :id"
            ),
            {"id": event_id, "error": error[:512]},
        )

    def list_dead(self, *, limit: int) -> List[DeadLetter]:
        rows = self._session.execute(
            text(
                "SELECT o.event_id, e.user_id, e.event_type, o.attempts, o.last_error "
                "FROM event_outbox o JOIN events e ON e.id = o.event_id "
                "WHERE o.dead_at IS NOT NULL ORDER BY o.dead_at DESC LIMIT :limit"
            ),
            {"limit": limit},
        )
        return [DeadLetter(*r) for r in rows]

    def replay(self, event_ids: Optional[Sequence[int]] = None) -> int:
        """Give dead letters a fresh set of attempts; ``None`` means all of them."""
        only = "" if event_ids is None else "AND event_id = ANY(:ids)"
        return self._session.execute(
            text(
                "UPDATE event_outbox SET dead_at = NULL, attempts = 0, last_error = NULL, "
                f"available_at = now(), created_at = now() WHERE dead_at IS NOT NULL {only}"
            ),
            {} if event_ids is None else {"ids": list(event_ids)},
        ).rowcount
