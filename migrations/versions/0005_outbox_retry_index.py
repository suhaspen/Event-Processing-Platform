"""Index outbox rows that were tried before, so looking for retries skips new ones.

Revision ID: 0005
Revises: 0004
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_event_outbox_retry", "event_outbox", ["available_at"],
        postgresql_where=sa.text("dead_at IS NULL AND attempts > 0"),
    )


def downgrade() -> None:
    op.drop_index("ix_event_outbox_retry", table_name="event_outbox")
