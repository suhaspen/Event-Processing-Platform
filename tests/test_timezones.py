"""Timestamps are stored as naive UTC, whatever offset the client sends."""
from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        ("2026-01-01T12:00:00+05:00", "2026-01-01T07:00:00"),
        ("2026-01-01T22:00:00-05:00", "2026-01-02T03:00:00"),
        ("2026-01-01T12:00:00Z", "2026-01-01T12:00:00"),
        ("2026-01-01T12:00:00", "2026-01-01T12:00:00"),  # no offset: taken as UTC
    ],
)
def test_occurred_at_is_converted_to_utc(client, sent, stored) -> None:
    r = client.post("/api/v1/events", json={"event_type": "tz", "occurred_at": sent})
    assert r.json()["occurred_at"] == stored


def test_list_filters_convert_offsets(client) -> None:
    client.post("/api/v1/events", json={"event_type": "tz", "occurred_at": "2026-01-01T07:00:00Z"})

    def total(**params) -> int:
        return client.get("/api/v1/events", params=params).json()["total"]

    # 12:30+05:00 is 07:30 UTC, after the event; 11:30+05:00 is 06:30 UTC, before it.
    assert total(until="2026-01-01T12:30:00+05:00") == 1
    assert total(until="2026-01-01T11:30:00+05:00") == 0
    assert total(since="2026-01-01T11:30:00+05:00") == 1
    assert total(since="2026-01-01T12:30:00+05:00") == 0
