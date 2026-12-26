"""Prometheus metrics. Labels take few, fixed values: never paths, ids or event types."""
from __future__ import annotations

import time

from prometheus_client import Counter, Histogram

_KNOWN_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests by route template", ["method", "route", "status"]
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "Time until the response was fully sent",
    ["method", "route"],
    buckets=(0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
ANALYTICS_CACHE = Counter(
    "analytics_cache_requests_total", "Analytics cache lookups by API reads", ["result"]
)
OUTBOX_EVENTS = Counter(
    "outbox_events_total",
    "Events handled by this outbox worker process. lease_expired means another worker "
    "claimed the event and never finished it, usually because it crashed.",
    ["outcome"],
)

# Create every series up front, so the first increment is visible to rate().
for _result in ("hit", "miss"):
    ANALYTICS_CACHE.labels(_result)
for _outcome in ("processed", "retried", "dead_lettered", "lease_expired"):
    OUTBOX_EVENTS.labels(_outcome)


class PrometheusMiddleware:
    """Counts and times requests. Plain ASGI: adds no task or thread per request."""

    def __init__(self, app) -> None:
        self._app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        status = 500  # stays if the app raises before responding

        async def record_status(message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        start = time.perf_counter()
        try:
            await self._app(scope, receive, record_status)
        finally:
            # Set by the router on a match, e.g. "/api/v1/events/{event_id}".
            route = getattr(scope.get("route"), "path", "unmatched")
            method = scope["method"] if scope["method"] in _KNOWN_METHODS else "OTHER"
            HTTP_DURATION.labels(method, route).observe(time.perf_counter() - start)
            HTTP_REQUESTS.labels(method, route, status).inc()
