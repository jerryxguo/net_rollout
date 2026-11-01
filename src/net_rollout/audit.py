"""Structured audit trail: every event is one JSON line on stdout and one document in MongoDB."""

import json
import logging
from typing import Any

from net_rollout.mongodb import RolloutStore, now

log = logging.getLogger(__name__)


class Audit:
    """Records the events of one run."""

    def __init__(self, store: RolloutStore, run_id: str) -> None:
        self.store = store
        self.run_id = run_id

    async def emit(self, event: str, device_name: str | None = None, **fields: Any) -> dict:
        """Log one event as a JSON line and store it. Returns the event document."""
        event_document = {
            "ts": now(),
            "run_id": self.run_id,
            "event": event,
            **({"device": device_name} if device_name else {}),
            **fields,
        }
        log.info(json.dumps(event_document, default=str, separators=(",", ":")))
        await self.store.add_event(event_document)
        return event_document
