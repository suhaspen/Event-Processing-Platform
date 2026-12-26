"""Give analytics snapshots an owner.

Existing rows aggregate every user's events, so no owner is correct for them. They keep
NULL and are never returned by the API.

Revision ID: 0002
Revises: 0001
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analytics_snapshots", sa.Column("user_id", sa.Integer()))
    op.create_foreign_key(
        "analytics_snapshots_user_id_fkey", "analytics_snapshots", "users", ["user_id"], ["id"]
    )
    op.create_index(
        "ix_analytics_snapshots_user_created", "analytics_snapshots", ["user_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_analytics_snapshots_user_created", "analytics_snapshots")
    op.drop_column("analytics_snapshots", "user_id")
