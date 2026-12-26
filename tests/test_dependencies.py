"""Guards for dependency combinations that pip accepts but that fail at runtime."""
from __future__ import annotations

from types import SimpleNamespace


def test_app_imports_with_email_validation() -> None:
    from app.schemas.user import UserCreate

    assert UserCreate(email="a@example.com", password="x").email == "a@example.com"


def test_kombu_redis_transport_accepts_installed_redis_client() -> None:
    """kombu checks the redis-py version only when the transport is first used."""
    from kombu.transport.redis import Channel

    assert Channel._get_client(SimpleNamespace(global_keyprefix="")) is not None
