"""Transactional outbox, processed-event counters, and one result per event and processor.

Existing events were processed inside their ingest request, so none are queued; the
counters start from them instead.

Revision ID: 0003
Revises: 0002
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "event_outbox",
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id"), primary_key=True,
                  autoincrement=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("lease_token", sa.String(32)),
        sa.Column("last_error", sa.String(512)),
        sa.Column("dead_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
    )
    op.create_index(
        "ix_event_outbox_due", "event_outbox", ["available_at"],
        postgresql_where=sa.text("dead_at IS NULL"),
    )
    op.create_table(
        "event_counters",
        sa.Column("event_type", sa.String(128), primary_key=True),
        sa.Column("processed", sa.BigInteger(), nullable=False),
    )
    op.execute(
        "INSERT INTO event_counters (event_type, processed) "
        "SELECT event_type, count(*) FROM events GROUP BY event_type"
    )
    op.create_unique_constraint(
        "uq_event_processor_results_event_processor",
        "event_processor_results",
        ["event_id", "processor_name"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_event_processor_results_event_processor", "event_processor_results", type_="unique"
    )
    op.drop_table("event_counters")
    op.drop_table("event_outbox")
