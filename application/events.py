"""Structured diagnostic events. Callers supply only safe metadata."""

import json
import logging
from datetime import datetime, timezone


# Uvicorn configures this logger hierarchy for the normal service entry point.
logger = logging.getLogger("uvicorn.error.heavy_metal")


def log_event(event: str, *, level: int = logging.INFO, **fields: str | int | None) -> None:
    payload = {
        "time": datetime.now(timezone.utc).isoformat(),
        "level": logging.getLevelName(level),
        "event": event,
        **fields,
    }
    logger.log(level, "%s", json.dumps(payload))
