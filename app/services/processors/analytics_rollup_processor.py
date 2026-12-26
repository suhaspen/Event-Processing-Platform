from __future__ import annotations

from app.db.models import EventRecord
from app.services.processors.base_processor import BaseProcessor, ProcessorResult


class AnalyticsRollupProcessor(BaseProcessor):
    """
    Counts processed events per type.

    This is not a substitute for read-time aggregate APIs; it feeds ``/metrics``.
    """

    @property
    def name(self) -> str:
        return "ingestion_counters"

    def process(self, event: EventRecord) -> ProcessorResult:
        return ProcessorResult(
            processor_name=self.name,
            output={"event_type": event.event_type},
            counts={event.event_type: 1},
        )
