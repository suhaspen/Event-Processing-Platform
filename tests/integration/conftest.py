"""
Fixtures backed by real PostgreSQL and Redis.

Set TEST_DATABASE_URL and TEST_REDIS_URL to run these tests. Without them they are
skipped locally, but fail in CI so the suite cannot silently lose coverage.
The database is wiped, so its name must end in ``_test``; the Redis DB is flushed.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Generator

import pytest
import redis
from alembic import command
from alembic.config import Config
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from app.api import deps
from app.db.session import get_db
from app.main import app
from app.models.user import User
from app.services.analytics_service import AnalyticsService


def _require(name: str) -> str:
    value = os.getenv(name)
    if value:
        return value
    if os.getenv("CI"):
        pytest.fail(f"{name} must be set in CI")
    pytest.skip(f"{name} is not set")


def alembic_config(url: str) -> Config:
    cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    cfg.attributes["url"] = url
    return cfg


def wipe(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))


@pytest.fixture(scope="session")
def pg_url() -> str:
    url = _require("TEST_DATABASE_URL")
    name = make_url(url).database or ""
    if not name.endswith("_test"):
        pytest.fail(f"refusing to wipe database {name!r}: its name must end in _test")
    return url


@pytest.fixture(scope="session")
def pg_engine(pg_url) -> Generator[Engine, None, None]:
    # Enough connections for every thread in the concurrency tests to hold one.
    engine = create_engine(pg_url, future=True, pool_size=50)
    wipe(engine)
    command.upgrade(alembic_config(pg_url), "head")
    yield engine
    engine.dispose()


@pytest.fixture
def pg_sessions(pg_engine) -> sessionmaker:
    """Session factory on empty tables, with users 1 (tester-key) and 2 (other-key)."""
    factory = sessionmaker(autocommit=False, autoflush=False, bind=pg_engine, future=True)
    with factory() as db:
        db.execute(
            text(
                "TRUNCATE users, events, event_processor_results, analytics_snapshots "
                "RESTART IDENTITY CASCADE"
            )
        )
        db.add(User(email="tester@example.com", hashed_password="x", api_key="tester-key"))
        db.flush()
        db.add(User(email="other@example.com", hashed_password="x", api_key="other-key"))
        db.commit()
    return factory


@pytest.fixture
def redis_client() -> redis.Redis:
    client = redis.Redis.from_url(_require("TEST_REDIS_URL"), decode_responses=True)
    client.flushdb()
    return client


@pytest.fixture
def pg_client(_test_app_db, pg_sessions, redis_client) -> TestClient:
    """The app on real Postgres and Redis, with real API key checks."""

    def _get_db() -> Generator[Session, None, None]:
        with pg_sessions() as db:
            yield db

    def _analytics(
        db: Session = Depends(get_db), user: User = Depends(deps.get_current_api_user)
    ) -> AnalyticsService:
        return AnalyticsService(db, user_id=user.id, redis_client=redis_client)

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[deps.get_analytics_service] = _analytics
    app.dependency_overrides[deps.get_redis_optional] = lambda: redis_client
    del app.dependency_overrides[deps.get_current_api_user]
    return TestClient(app)
