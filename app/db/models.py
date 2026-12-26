from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint, func, literal, text

from app.db.session import Base
from app.models import user  # noqa: F401  - foreign keys below need the users table registered

# Sentinel for UNIQUE index: real user ids are positive FKs; NULL user_id maps here.
IDEMPOTENCY_USER_SCOPE_SENTINEL = -1


class EventRecord(Base):
    """
    Append-only domain event stored for processing and analytics.

    Idempotency: partial UNIQUE on (COALESCE(user_id, -1), idempotency_key) when key is set,
    so concurrent inserts dedupe at the database (see ``EventRepository.insert``).
    """

    __tablename__ = "events"

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(128), nullable=False, index=True)
    source = Column(String(256), nullable=True, index=True)
    payload = Column(JSON, nullable=False)
    occurred_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    idempotency_key = Column(String(128), nullable=True, index=True)

    __table_args__ = (
        Index(
            "ux_events_user_idem_scope",
            func.coalesce(user_id, literal(IDEMPOTENCY_USER_SCOPE_SENTINEL)),
            idempotency_key,
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )


class EventProcessorResult(Base):
    """Persisted output of a processor run for a single event (audit / downstream reads)."""

    __tablename__ = "event_processor_results"

    id = Column(Integer, primary_key=True, index=True)
    event_id = Column(Integer, ForeignKey("events.id"), nullable=False, index=True)
    processor_name = Column(String(64), nullable=False, index=True)
    skipped = Column(Boolean, default=False, nullable=False)
    output_json = Column(JSON, nullable=False)
    message = Column(String(512), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "event_id", "processor_name", name="uq_event_processor_results_event_processor"
        ),
    )


class EventOutbox(Base):
    """Events awaiting processing; see ``OutboxRepository``. Deleted once processed."""

    __tablename__ = "event_outbox"

    event_id = Column(Integer, ForeignKey("events.id"), primary_key=True, autoincrement=False)
    attempts = Column(Integer, server_default="0", nullable=False)
    available_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    lease_token = Column(String(32), nullable=True)
    last_error = Column(String(512), nullable=True)
    dead_at = Column(DateTime(timezone=True), nullable=True)
    # When it was queued; replaying a dead letter queues it again
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_event_outbox_due", available_at, postgresql_where=text("dead_at IS NULL")),
        # Usually almost empty. Without it, finding retries means reading every new row too.
        Index(
            "ix_event_outbox_retry",
            available_at,
            postgresql_where=text("dead_at IS NULL AND attempts > 0"),
        ),
    )


class EventCounter(Base):
    """Processed events per type, updated in the transaction that finishes them."""

    __tablename__ = "event_counters"

    event_type = Column(String(128), primary_key=True)
    processed = Column(BigInteger, nullable=False)


class OutboxOutcome(Base):
    """
    Totals of what went wrong with claimed events. Kept here, not in worker memory, so
    they are exact across worker crashes. Successes are in ``EventCounter``.
    """

    __tablename__ = "outbox_outcomes"

    outcome = Column(String(32), primary_key=True)
    total = Column(BigInteger, nullable=False)


class AnalyticsSnapshotRecord(Base):
    """
    Persisted materialization of a computed analytics view (audit + cold recovery).

    Written when aggregates are computed on a cache miss, in addition to Redis caching.
    """

    __tablename__ = "analytics_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    # NULL only on rows from before snapshots had owners; those mix users and are never served.
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    snapshot_kind = Column(String(32), nullable=False, index=True)
    window_hours = Column(Float, nullable=False)
    window_start = Column(DateTime, nullable=False)
    window_end = Column(DateTime, nullable=False)
    total_events = Column(Integer, nullable=True)
    unique_event_types = Column(Integer, nullable=True)
    counts_by_type = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    __table_args__ = (Index("ix_analytics_snapshots_user_created", "user_id", "created_at"),)
