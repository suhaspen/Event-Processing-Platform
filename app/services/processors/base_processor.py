from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from app.db.models import EventRecord


@dataclass
class ProcessorResult:
    """Outcome of one processor execution (persisted to ``event_processor_results``)."""

    processor_name: str
    skipped: bool = False
    output: Dict[str, Any] = field(default_factory=dict)
    message: Optional[str] = None
    # Processed-event counts to add, by event type
    counts: Dict[str, int] = field(default_factory=dict)


class BaseProcessor(ABC):
    """
    Pluggable unit of work run by the outbox worker after an event commits.

    An event can be processed more than once if a worker dies, so processors must not act
    on the outside world. They describe their effects in the result, and the worker commits
    those together with the removal of the event from the outbox.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable identifier stored with persisted outputs."""

    def should_process(self, event: EventRecord) -> bool:
        return True

    @abstractmethod
    def process(self, event: EventRecord) -> ProcessorResult:
        """Return the outcome. Raise to have the event retried later."""
