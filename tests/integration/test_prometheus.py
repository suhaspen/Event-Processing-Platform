from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import text

from app.core.config import get_settings
from app.main import app
from app.repositories.outbox_repository import OutboxRepository
from app.schemas.events import EventCreate
from app.services.event_ingestion_service import EventIngestionService
from app.services.processors.base_processor import BaseProcessor, ProcessorResult
from app.workers.outbox import OutboxConfig, OutboxWorker

OWNER = {"X-API-Key": "tester-key"}
REPO = Path(__file__).resolve().parents[2]


def _sample(body: str, name: str) -> float:
    return float(re.search(rf"^{name} (\S+)$", body, re.M).group(1))


def _requests(route: str, status: int, method: str = "GET") -> float:
    labels = {"method": method, "route": route, "status": str(status)}
    return REGISTRY.get_sample_value("http_requests_total", labels) or 0


def test_requests_are_labelled_by_route_template(pg_client) -> None:
    template = "/api/v1/events/{event_id}"
    before = _requests(template, 404), _requests("unmatched", 404)
    for i in (98765, 98766):
        pg_client.get(f"/api/v1/events/{i}", headers=OWNER)
    pg_client.get("/no/such/path-98767")
    assert (_requests(template, 404), _requests("unmatched", 404)) == (before[0] + 2, before[1] + 1)
    body = pg_client.get("/metrics").text
    assert "9876" not in body
    assert f'http_request_duration_seconds_count{{method="GET",route="{template}"}}' in body


def test_unhandled_errors_count_as_500(pg_client, monkeypatch) -> None:
    def explode(self, *args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(OutboxRepository, "statuses", explode)
    route = "/api/v1/events"
    before = _requests(route, 500)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get(route, headers=OWNER).status_code == 500
    assert _requests(route, 500) == before + 1


def test_error_series_exists_before_the_first_error(pg_client) -> None:
    """Otherwise rate() has no earlier sample and the first burst of errors shows as zero."""
    pg_client.get("/api/v1/health/live")
    labels = {"method": "GET", "route": "/api/v1/health/live", "status": "500"}
    assert REGISTRY.get_sample_value("http_requests_total", labels) == 0


def test_cache_hits_and_misses_are_counted(pg_client) -> None:
    def counts() -> list[float]:
        name = "analytics_cache_requests_total"
        return [REGISTRY.get_sample_value(name, {"result": r}) for r in ("hit", "miss")]

    hits, misses = counts()
    for _ in range(3):
        pg_client.get("/api/v1/analytics/summary", headers=OWNER)
    assert counts() == [hits + 2, misses + 1]


def test_outbox_gauges_come_from_the_database(pg_client, pg_engine) -> None:
    assert _sample(pg_client.get("/metrics").text, "outbox_oldest_pending_age_seconds") == 0
    for _ in range(3):
        pg_client.post("/api/v1/events", json={"event_type": "t"}, headers=OWNER)
    with pg_engine.begin() as conn:
        conn.execute(text("UPDATE event_outbox SET dead_at = now() WHERE event_id = 1"))
        conn.execute(
            text("UPDATE event_outbox SET created_at = now() - interval '90 s' WHERE event_id = 2")
        )
    body = pg_client.get("/metrics").text
    assert _sample(body, "outbox_pending_events") == 2
    assert _sample(body, "outbox_dead_letter_events") == 1
    assert 90 <= _sample(body, "outbox_oldest_pending_age_seconds") < 100


def test_worker_outcomes(pg_client, pg_sessions, pg_engine) -> None:
    class Bad(BaseProcessor):
        name = "bad"

        def process(self, event) -> ProcessorResult:
            if event.event_type == "bad":
                raise RuntimeError("boom")
            return ProcessorResult(self.name)

    with pg_sessions() as db:
        for t in ("ok", "bad", "ok"):
            EventIngestionService(db, user_id=1).ingest_one(EventCreate(event_type=t))
        db.commit()
    worker = OutboxWorker(pg_sessions, [Bad()], OutboxConfig(max_attempts=3, backoff_base_seconds=0))
    worker.claim(retries=False, limit=1)  # crash: event 1 is claimed and never finished
    with pg_engine.begin() as conn:
        conn.execute(text("UPDATE event_outbox SET available_at = now() WHERE event_id = 1"))
    while worker.run_once():
        pass
    body = pg_client.get("/metrics").text
    assert {
        o: _sample(body, f'outbox_events_total{{outcome="{o}"}}')
        for o in ("retried", "dead_lettered", "lease_expired")
    } == {"retried": 2, "dead_lettered": 1, "lease_expired": 1}


def test_metrics_token(pg_client, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "metrics_token", "s3cret")
    assert pg_client.get("/metrics").status_code == 401
    assert pg_client.get("/metrics", headers={"Authorization": "Bearer nope"}).status_code == 401
    ok = pg_client.get("/metrics", headers={"Authorization": "Bearer s3cret"})
    assert ok.status_code == 200


def test_dashboard_only_uses_exported_metrics(pg_client) -> None:
    """Catches a metric renamed in code but not in the dashboard."""
    board = json.loads((REPO / "monitoring/grafana/dashboards/event-platform.json").read_text())
    used = {
        name
        for panel in board["panels"]
        for target in panel["targets"]
        for name in re.findall(r"\b(?:http|outbox|analytics)_[a-z_]+", target["expr"])
    }
    pg_client.get("/api/v1/health/live")
    body = pg_client.get("/metrics").text
    assert len(used) >= 7
    assert {n for n in used if not re.search(rf"^{n}[ {{]", body, re.M)} == set()
