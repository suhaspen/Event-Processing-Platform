"""One user must never see another user's events or analytics."""
from __future__ import annotations

import pytest

OWNER = {"X-API-Key": "tester-key"}
OTHER = {"X-API-Key": "other-key"}


@pytest.fixture
def owned_event(client) -> dict:
    r = client.post(
        "/api/v1/events",
        json={"event_type": "secret", "source": "s", "payload": {"card": "4242"}},
        headers=OWNER,
    )
    assert r.status_code == 200
    return r.json()


def test_event_detail_is_404_for_another_user(client, owned_event) -> None:
    path = f"/api/v1/events/{owned_event['id']}"
    assert client.get(path, headers=OWNER).status_code == 200

    foreign = client.get(path, headers=OTHER)
    missing = client.get("/api/v1/events/999999", headers=OTHER)
    assert foreign.status_code == 404
    # Identical bodies, so a caller cannot tell "exists but not yours" from "absent".
    assert foreign.json() == missing.json()


def test_event_list_and_total_are_scoped(client, owned_event) -> None:
    for params in ({}, {"event_type": "secret"}, {"source": "s"}):
        other = client.get("/api/v1/events", params=params, headers=OTHER).json()
        assert (other["items"], other["total"]) == ([], 0)
        assert client.get("/api/v1/events", params=params, headers=OWNER).json()["total"] == 1


def test_analytics_are_scoped(client, owned_event) -> None:
    assert client.get("/api/v1/analytics/summary", headers=OTHER).json()["total_events"] == 0
    assert client.get("/api/v1/analytics/by-type", headers=OTHER).json()["counts_by_type"] == []
    assert client.get("/api/v1/analytics/summary", headers=OWNER).json()["total_events"] == 1


def test_snapshots_are_scoped(client, owned_event) -> None:
    client.get("/api/v1/analytics/summary", headers=OWNER)
    client.get("/api/v1/analytics/by-type", headers=OWNER)
    path = "/api/v1/analytics/snapshots"
    assert len(client.get(path, headers=OWNER).json()["items"]) == 2
    assert client.get(path, headers=OTHER).json()["items"] == []
