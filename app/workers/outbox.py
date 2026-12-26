"""
Outbox worker: runs processors for committed events, with retries and dead letters.

    python -m app.workers.outbox run
    python -m app.workers.outbox dead [--limit N]
    python -m app.workers.outbox replay (--all | EVENT_ID ...)

Delivery is at-least-once: an event is run again if its worker dies. Its effects are
applied once, because results, counters and the outbox delete commit together.
"""
from __future__ import annotations

import argparse
import logging
import random
import signal
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Sequence

from prometheus_client import start_http_server
from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.metrics import OUTBOX_EVENTS
from app.db.models import EventProcessorResult, EventRecord
from app.repositories.event_counter_repository import EventCounterRepository
from app.repositories.outbox_repository import Claim, OutboxRepository
from app.services.processors.base_processor import BaseProcessor, ProcessorResult

logger = logging.getLogger(__name__)

HEARTBEAT_FILE = Path("/tmp/outbox-worker-heartbeat")


@dataclass(frozen=True)
class OutboxConfig:
    batch_size: int = 100
    lease_seconds: float = 60
    max_attempts: int = 8
    backoff_base_seconds: float = 2
    backoff_cap_seconds: float = 300
    poll_seconds: float = 0.5

    @classmethod
    def from_settings(cls) -> "OutboxConfig":
        s = get_settings()
        return cls(
            batch_size=s.outbox_batch_size,
            lease_seconds=s.outbox_lease_seconds,
            max_attempts=s.outbox_max_attempts,
            backoff_base_seconds=s.outbox_backoff_base_seconds,
            backoff_cap_seconds=s.outbox_backoff_cap_seconds,
            poll_seconds=s.outbox_poll_seconds,
        )


def backoff_delay(attempts: int, cfg: OutboxConfig) -> float:
    """Full jitter: uniform between zero and an exponentially growing, capped limit."""
    limit = min(cfg.backoff_cap_seconds, cfg.backoff_base_seconds * 2 ** (attempts - 1))
    return random.uniform(0, limit)


class OutboxWorker:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        processors: Sequence[BaseProcessor],
        cfg: OutboxConfig,
    ) -> None:
        self._sessions = session_factory
        self._processors = list(processors)
        self._cfg = cfg

    def run_once(self) -> int:
        """Claim and process one batch of new events and one retry; returns events claimed."""
        total = 0
        # A retried event may be the one that killed its last worker, so it runs alone:
        # otherwise it would use up the attempts of every event claimed alongside it.
        for retries, limit in ((False, self._cfg.batch_size), (True, 1)):
            claim = self.claim(retries=retries, limit=limit)
            if claim.event_ids:
                self.process(claim)
                total += len(claim.event_ids)
        return total

    def claim(self, *, retries: bool, limit: int) -> Claim:
        with self._sessions() as db:
            repo = OutboxRepository(db)
            if retries:
                buried = repo.bury_exhausted(max_attempts=self._cfg.max_attempts)
                if buried:
                    logger.error("dead-lettered %s events after repeated crashes", buried)
            claim = repo.claim(
                limit=limit, lease_seconds=self._cfg.lease_seconds, retries=retries
            )
            db.commit()
        if retries and buried:
            OUTBOX_EVENTS.labels("dead_lettered").inc(buried)
        OUTBOX_EVENTS.labels("lease_expired").inc(claim.lease_expired)
        return claim

    def process(self, claim: Claim) -> None:
        try:
            self._process_together(claim)
        except Exception as exc:  # noqa: BLE001
            # Processor errors are handled per event, so this is a failed write. Split the
            # batch to find the event at fault; if the database is down, the next write
            # raises too and the lease expires.
            if len(claim.event_ids) > 1:
                logger.warning("batch write failed, processing one by one: %s", exc)
                for event_id in claim.event_ids:
                    self.process(Claim(claim.token, [event_id]))
                return
            with self._sessions() as db:
                failed = [
                    self._record_failure(db, event_id, attempts, exc)
                    for event_id, attempts in OutboxRepository(db).lock_claimed(claim).items()
                ]
                db.commit()
            self._count(failed)

    def _process_together(self, claim: Claim) -> None:
        with self._sessions() as db:
            outbox = OutboxRepository(db)
            owned = outbox.lock_claimed(claim)
            if len(owned) < len(claim.event_ids):
                logger.warning("lost the lease on %s events", len(claim.event_ids) - len(owned))
            if not owned:
                return

            done: List[int] = []
            failed: List[str] = []
            results: List[dict] = []
            counts: Counter[str] = Counter()
            events = db.scalars(
                select(EventRecord).where(EventRecord.id.in_(list(owned))).order_by(EventRecord.id)
            )
            for event in events:
                try:
                    outcome = self._run_processors(event)
                except Exception as exc:  # noqa: BLE001
                    failed.append(self._record_failure(db, event.id, owned[event.id], exc))
                    continue
                done.append(event.id)
                for r in outcome:
                    counts.update(r.counts)
                    results.append(
                        {
                            "event_id": event.id,
                            "processor_name": r.processor_name,
                            "skipped": r.skipped,
                            "output_json": r.output,
                            "message": r.message[:512] if r.message else None,
                        }
                    )
            if results:
                db.execute(insert(EventProcessorResult.__table__), results)
            outbox.delete(done)
            # Last, because it locks rows that every worker updates.
            EventCounterRepository(db).add(counts)
            db.commit()
        self._count(["processed"] * len(done) + failed)

    @staticmethod
    def _count(outcomes: Sequence[str]) -> None:
        """Update metrics, after the commit so they never count work that was rolled back."""
        for outcome, n in Counter(outcomes).items():
            OUTBOX_EVENTS.labels(outcome).inc(n)

    def _run_processors(self, event: EventRecord) -> List[ProcessorResult]:
        return [p.process(event) for p in self._processors if p.should_process(event)]

    def _record_failure(self, db: Session, event_id: int, attempts: int, exc: Exception) -> str:
        """Schedule a retry or dead-letter the event; returns the outcome."""
        error = f"{type(exc).__name__}: {exc}"
        outbox = OutboxRepository(db)
        if attempts >= self._cfg.max_attempts:
            logger.error("dead-lettered event %s after %s attempts: %s", event_id, attempts, error)
            outbox.bury(event_id, error=error)
            return "dead_lettered"
        delay = backoff_delay(attempts, self._cfg)
        logger.warning("event %s attempt %s failed, retry in %.1fs: %s",
                       event_id, attempts, delay, error)
        outbox.retry_later(event_id, delay_seconds=delay, error=error)
        return "retried"

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            HEARTBEAT_FILE.touch()
            try:
                claimed = self.run_once()
            except Exception:  # noqa: BLE001  - e.g. the database restarted; leases recover
                logger.exception("outbox iteration failed")
                claimed = 0
            if not claimed:
                stop.wait(self._cfg.poll_seconds)


def main() -> None:
    from app.core.logging_config import configure_logging
    from app.db.session import SessionLocal
    from app.services.processors.registry import build_default_processors

    parser = argparse.ArgumentParser(prog="python -m app.workers.outbox")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="process events until stopped")
    dead = commands.add_parser("dead", help="list dead letters, newest first")
    dead.add_argument("--limit", type=int, default=50)
    replay = commands.add_parser("replay", help="retry dead letters")
    replay.add_argument("event_ids", type=int, nargs="*")
    replay.add_argument("--all", action="store_true")
    args = parser.parse_args()

    if args.command == "run":
        configure_logging()
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())  # finish the current batch, then exit
        port = get_settings().outbox_metrics_port
        if port:
            start_http_server(port)
        logger.info("outbox worker started")
        OutboxWorker(
            SessionLocal, build_default_processors(), OutboxConfig.from_settings()
        ).run_forever(stop)
        return

    with SessionLocal() as db:
        repo = OutboxRepository(db)
        if args.command == "dead":
            for d in repo.list_dead(limit=args.limit):
                print(f"event={d.event_id} user={d.user_id} type={d.event_type} "
                      f"attempts={d.attempts} error={d.last_error}")
            return
        if args.all == bool(args.event_ids):
            parser.error("replay needs either event ids or --all")
        count = repo.replay(None if args.all else args.event_ids)
        db.commit()
        print(f"replayed {count}")


if __name__ == "__main__":
    main()
