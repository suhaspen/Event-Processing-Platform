"""Initial schema, including the partial unique index for idempotency keys.

Revision ID: 0001
Revises:
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# Dedupes per user; NULL user_id maps to -1 because NULLs never conflict in a unique index.
IDEMPOTENCY_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_events_user_idem_scope "
    "ON events (coalesce(user_id, -1), idempotency_key) "
    "WHERE idempotency_key IS NOT NULL"
)


def upgrade() -> None:
    # Databases made by the old startup create_all() already hold these tables: adopt them.
    if not context.is_offline_mode() and sa.inspect(op.get_bind()).has_table("events"):
        op.execute(IDEMPOTENCY_INDEX)
        return

    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("hashed_password", sa.String(), nullable=False),
        sa.Column("is_active", sa.Boolean()),
        sa.Column("api_key", sa.String()),
        sa.Column("created_at", sa.DateTime()),
    )
    op.create_index("ix_users_id", "users", ["id"])
    op.create_index("ix_users_email", "users", ["email"], unique=True)
    op.create_index("ix_users_api_key", "users", ["api_key"], unique=True)

    op.create_table(
        "events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_type", sa.String(128), nullable=False),
        sa.Column("source", sa.String(256)),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("idempotency_key", sa.String(128)),
    )
    for column in ("id", "event_type", "source", "occurred_at", "user_id", "idempotency_key"):
        op.create_index(f"ix_events_{column}", "events", [column])
    op.execute(IDEMPOTENCY_INDEX)

    op.create_table(
        "event_processor_results",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id"), nullable=False),
        sa.Column("processor_name", sa.String(64), nullable=False),
        sa.Column("skipped", sa.Boolean(), nullable=False),
        sa.Column("output_json", sa.JSON(), nullable=False),
        sa.Column("message", sa.String(512)),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    for column in ("id", "event_id", "processor_name"):
        op.create_index(f"ix_event_processor_results_{column}", "event_processor_results", [column])

    op.create_table(
        "analytics_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("snapshot_kind", sa.String(32), nullable=False),
        sa.Column("window_hours", sa.Float(), nullable=False),
        sa.Column("window_start", sa.DateTime(), nullable=False),
        sa.Column("window_end", sa.DateTime(), nullable=False),
        sa.Column("total_events", sa.Integer()),
        sa.Column("unique_event_types", sa.Integer()),
        sa.Column("counts_by_type", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    for column in ("id", "snapshot_kind", "created_at"):
        op.create_index(f"ix_analytics_snapshots_{column}", "analytics_snapshots", [column])


def downgrade() -> None:
    op.drop_table("analytics_snapshots")
    op.drop_table("event_processor_results")
    op.drop_table("events")
    op.drop_table("users")
