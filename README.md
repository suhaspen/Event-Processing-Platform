# Event Processing & Analytics Platform

FastAPI service for **ingesting append-only domain events**, persisting them in **PostgreSQL**, running a **processor chain** through a **transactional outbox**, exposing **Redis-backed analytics** with **snapshot audit rows**, and optional **Celery** maintenance after ingest (cache invalidate + aggregate pre-warm).

## Architecture (high level)

1. **Client** → `POST /api/v1/events` (or `/batch`) with `X-API-Key`.
2. **EventIngestionService** normalizes payload, enforces **idempotency** (a partial unique index on user and `idempotency_key`), and inserts `events` plus an `event_outbox` row in one transaction. The response reports `processing_status: "pending"`.
3. **Outbox worker** (`python -m app.workers.outbox run`) claims queued events, runs the **processors**, and commits their results, counters and the removal from the outbox together.
4. **Analytics invalidation**, after the transaction commits: inline Redis `SCAN` delete of that user's keys, **or** enqueue **`post_ingestion_analytics_task`** when `CELERY_BROKER_URL` is set (worker invalidates and **pre-warms** windows from `ANALYTICS_PREWARM_WINDOW_HOURS`). Ingests by one user within `ANALYTICS_REFRESH_DELAY_SECONDS` share a single task.
5. **Reads**: `GET /analytics/*` uses Redis cache + Postgres aggregates + optional `analytics_snapshots` rows. Every read is limited to the caller's own events; another user's event returns 404.


## Stack

- Python 3.11+ (Dockerfile), FastAPI, Pydantic v2, SQLAlchemy 2.x
- PostgreSQL (recommended) or SQLite (`DATABASE_URL`)
- Redis (rate limits, analytics cache, optional Celery broker)
- Celery 5.x (optional background maintenance)


## Configuration

Copy `.env.example` to `.env`. Important variables:

| Variable | Purpose |
|----------|---------|
| `DATABASE_URL` | SQLAlchemy URL |
| `REDIS_URL` | Cache, rate limits, default Celery broker if broker unset |
| `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` | When set, post-ingest analytics maintenance runs async |
| `SECRET_KEY` | JWT signing (**change in production**) |
| `CORS_ALLOW_ORIGINS` | `*` or comma-separated list |
| `RATE_LIMIT_*` / `AUTH_RATE_LIMIT_*` | Redis fixed-window limits |
| `READINESS_REQUIRE_REDIS` | If `true`, `/health/ready` is 503 when Redis is down |
| `ANALYTICS_PREWARM_WINDOW_HOURS` | Comma-separated floats for worker pre-warm (e.g. `1,24`) |
| `OUTBOX_*` | Batch size, lease, attempts, backoff and polling of the outbox worker |
| `METRICS_TOKEN` | If set, Prometheus must send it as a bearer token to read `/metrics` |
| `ANALYTICS_CACHE_TTL_SECONDS` | Redis TTL for aggregate JSON payloads |

## API (`/api/v1`)

| Method | Path | Notes |
|--------|------|-------|
| POST | `/auth/signup`, `/auth/login` | Per-IP **Redis** rate limits |
| POST | `/auth/api-key` | JWT only; rotate API key |
| POST | `/events`, `/events/batch` | Ingest; per-user Redis rate limits |
| GET | `/events`, `/events/{id}` | List/filter; detail |
| GET | `/analytics/summary`, `/by-type`, `/snapshots` | Aggregates + audit |
| GET | `/health`, `/health/live`, `/health/ready`, `/metrics` | Probes + counters |

**Errors:** Most `HTTPException` responses use `{"error": {"code", "message"}}` (including **429**).

## Health endpoints

- **`/health/live`** — process up (always 200 if the server runs).
- **`/health/ready`** — database required; Redis required only if `READINESS_REQUIRE_REDIS=true` (503 when not satisfied).
- **`/health`** — informational 200 with `database_connected` / `redis_connected` flags (backward compatible).


## Docker Compose

Full stack (API, Postgres, Redis, workers, Prometheus and Grafana):

```bash
docker compose up --build
```

- API: `http://localhost:8000`
- Grafana dashboard: `http://localhost:3000`; Prometheus: `http://localhost:9090` (both on this machine only)
- Postgres: `localhost:5432`, database **`event_platform`**
- Override `SECRET_KEY` via environment when deploying.

## AWS EC2 (outline)

1. Launch an EC2 instance (Ubuntu LTS). Open **80/443** (reverse proxy) and **22** (SSH) as needed.
2. Install Docker Engine + Docker Compose plugin (or run **RDS** for Postgres and **ElastiCache** for Redis instead of containers).
3. Copy the project (git clone), create `.env` with production `DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `CORS_ALLOW_ORIGINS`, and `CELERY_BROKER_URL` pointing at your Redis.
4. `docker compose up -d` **or** split services: run **RDS + ElastiCache**, point API/worker containers at those endpoints.
5. Put **ALB** or nginx in front; wire **target group health check** to `GET /api/v1/health/ready` (HTTP 200).
6. Use **IAM roles** instead of long-lived keys if you add AWS SDK usage later.

*(This repo ships Compose and a production-oriented Dockerfile; it does not provision AWS resources automatically.)*

## Example request flow

1. `POST /auth/signup` → `POST /auth/login` → receive `access_token` and `api_key`.
2. `POST /api/v1/events` with header `X-API-Key: <api_key>` and JSON body `{ "event_type": "order.placed", "payload": { "sku": "a" } }`.
3. `GET /api/v1/analytics/summary?window_hours=24` — cached after first miss; worker may have pre-warmed windows if Celery is enabled.

## Database migrations

Alembic owns the schema; the API no longer creates tables at startup. Compose runs migrations
before the API and worker start. Outside Compose, run:

```bash
alembic upgrade head
```

A database created by an older version of this app is adopted by the first migration with its data intact.

## Tests

`python -m pytest` runs the unit tests on in-memory SQLite. Tests in `tests/integration` need real
PostgreSQL and Redis, and are skipped unless both are configured. They **wipe** the database they are given,
so its name must end in `_test`:

```bash
TEST_DATABASE_URL=postgresql+psycopg2://postgres:postgres@localhost:5432/event_platform_test \
TEST_REDIS_URL=redis://localhost:6379/15 python -m pytest
```

CI runs both sets against service containers.

## Limitations / future work

- **Idempotency:** the unique index guarantees one row per user and key, even for simultaneous requests. A replay returns the original event and does not check that the payload matches.
- **SQLite** can ingest and read, but the outbox worker needs PostgreSQL.
- **Processing order** is not guaranteed across workers or retries.
- **Stale analytics:** a read that starts before an ingest commits can still cache the old totals just after invalidation. They last at most `ANALYTICS_CACHE_TTL_SECONDS`.
- **Old timestamps:** `occurred_at` values sent with a UTC offset before the conversion fix were stored without it, and cannot be corrected because the offset was not kept.
- **Metrics:** `/api/v1/metrics` (JSON) is unauthenticated and reports the total event count across users. So is `/metrics` (Prometheus) unless `METRICS_TOKEN` is set.
- **One API process:** HTTP and cache metrics live in that process's memory. Running several uvicorn workers would need `prometheus_client`'s multiprocess mode.
- **Cache invalidation:** `SCAN` for `analytics:<user>:*` walks the whole keyspace, so it gets expensive at very large key counts.
- **Blocking handlers:** route handlers are sync; heavy work is partially offloaded via **Celery** when configured.

## Event processing

`POST /events` returns before processors run. Poll `GET /events/{id}`: `processing_status` moves from
`pending` to `processed` (with `processor_outputs`) or `dead_lettered`.

- **Delivery is at-least-once; effects are applied once.** An event is run again if its worker dies, but results, counters and the outbox delete commit in one transaction. This covers PostgreSQL only: a processor that called an outside service would need its own idempotency key.
- **Claiming:** `FOR UPDATE SKIP LOCKED`, then a lease (`OUTBOX_LEASE_SECONDS`). If a worker crashes, others claim its events when the lease ends. A random lease token stops a worker that was only slow from committing work another has taken over.
- **Retries:** exponential backoff with full jitter. Attempts are counted when an event is claimed, so one that crashes its worker still runs out of them. Retried events are claimed one at a time.
- **Dead letters:** after `OUTBOX_MAX_ATTEMPTS`. Inspect and replay them with:

```bash
docker compose exec outbox-worker python -m app.workers.outbox dead
```

```bash
docker compose exec outbox-worker python -m app.workers.outbox replay --all
```

Processors live in `app/services/processors/`: **ingestion counters**, and optional **pairwise scoring** (env-gated).
Run more workers with `docker compose up --scale outbox-worker=3`.

## Monitoring

`GET /metrics` serves Prometheus metrics. The Grafana dashboard shows request rate, p50/p95 latency,
error rate, cache hit rate, outbox depth, age of the oldest pending event, processed events, retries and dead letters.

- **Outbox figures come from PostgreSQL**, read by the API on each scrape. They stay correct when workers crash, restart or are all down. Each scrape scans the outbox table.
- **Routes are labelled by template** (`/api/v1/events/{event_id}`), so ids never create new series.
- **p50 and p95 are estimates** interpolated from histogram buckets. Use `benchmarks/` for exact figures.
- Grafana allows viewing without a login. Set `GRAFANA_ADMIN_PASSWORD` before exposing it anywhere.

## Offline ML training

```bash
.venv/bin/python -m app.ml.train_model
```

Uses `data/demo_training_matchups.csv` and writes artifacts under `artifacts/`.
