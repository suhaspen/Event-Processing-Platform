from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from app.schemas.events import EventCreate


def to_naive_utc(value: datetime) -> datetime:
    """Convert to UTC and drop the offset (columns are naive UTC). Naive input is taken as UTC."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


class EventNormalizer:
    """
    Normalizes inbound events before persistence.

    Keeps processing logic out of HTTP handlers and repositories.
    """

    @staticmethod
    def normalize(
        data: EventCreate,
        *,
        default_occurred_at: Optional[datetime] = None,
    ) -> Tuple[str, Optional[str], Dict[str, Any], datetime]:
        now = default_occurred_at or datetime.now(timezone.utc).replace(tzinfo=None)
        occurred = to_naive_utc(data.occurred_at or now)
        payload = dict(data.payload) if data.payload is not None else {}
        return (
            data.event_type.strip(),
            data.source.strip() if data.source else None,
            payload,
            occurred,
        )
