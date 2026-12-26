"""Worker process for test_outbox_crash.py, with processors that misbehave on purpose."""
from __future__ import annotations

import os
import random
import signal
import sys
import threading
import time

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.processors.base_processor import BaseProcessor, ProcessorResult
from app.services.processors.registry import build_default_processors
from app.workers.outbox import OutboxConfig, OutboxWorker

CONFIG = OutboxConfig(
    batch_size=25, lease_seconds=0.5, max_attempts=6, backoff_base_seconds=0.02, poll_seconds=0.02
)


class Hostile(BaseProcessor):
    name = "hostile"

    def process(self, event) -> ProcessorResult:
        time.sleep(0.001)  # widen the window for a kill to land mid-batch
        if event.event_type == "killer":
            os.kill(os.getpid(), signal.SIGKILL)
        if event.event_type == "poison":
            raise RuntimeError("always fails")
        if event.event_type == "flaky" and random.random() < 0.2:
            raise RuntimeError("sometimes fails")
        return ProcessorResult(processor_name=self.name)


if __name__ == "__main__":
    sessions = sessionmaker(create_engine(sys.argv[1]), autoflush=False)
    processors = [*build_default_processors(), Hostile()]
    OutboxWorker(sessions, processors, CONFIG).run_forever(threading.Event())
