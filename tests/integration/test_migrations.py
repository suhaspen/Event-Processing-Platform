from __future__ import annotations

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text

from app.db.session import Base
from tests.integration.conftest import alembic_config, wipe


@pytest.fixture
def empty_db(pg_engine, pg_url):
    """An empty schema; the migrated one is restored afterwards."""
    wipe(pg_engine)
    yield pg_engine
    wipe(pg_engine)
    command.upgrade(alembic_config(pg_url), "head")


def _index_sql(conn) -> str:
    return conn.execute(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ux_events_user_idem_scope'")
    ).scalar_one()


def test_migrated_schema_matches_models(empty_db, pg_url) -> None:
    command.upgrade(alembic_config(pg_url), "head")
    with empty_db.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
        migrated = _index_sql(conn)

    # compare_metadata skips expression indexes, so compare this one's definition directly.
    wipe(empty_db)
    Base.metadata.create_all(empty_db)
    with empty_db.connect() as conn:
        assert migrated == _index_sql(conn)


def test_database_from_old_create_all_is_adopted(empty_db, pg_url) -> None:
    """Existing installs have the 0001 tables, some data, and no alembic_version table."""
    cfg = alembic_config(pg_url)
    command.upgrade(cfg, "0001")
    with empty_db.begin() as conn:
        conn.execute(text("DROP TABLE alembic_version"))
        conn.execute(text("INSERT INTO users (email, hashed_password) VALUES ('a@b.c', 'x')"))

    command.upgrade(cfg, "head")
    with empty_db.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM users")).scalar_one() == 1
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []


def test_downgrade_to_base(empty_db, pg_url) -> None:
    cfg = alembic_config(pg_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    with empty_db.connect() as conn:
        tables = conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).scalars().all()
    assert tables == ["alembic_version"]
