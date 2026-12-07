"""Append-only JSON Lines audit log of every tool call decision."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

REDACTED = "[REDACTED]"


def redact(value: Any, keys: Iterable[str]) -> Any:
    """Recursively mask values whose key contains any of ``keys`` (case-insensitive)."""
    needles = tuple(k.lower() for k in keys)
    return _redact(value, needles)


def _redact(value: Any, needles: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        return {
            k: REDACTED if any(n in str(k).lower() for n in needles) else _redact(v, needles)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v, needles) for v in value]
    return value


class AuditLog:
    def __init__(self, path: str | Path | None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self.events: list[dict[str, Any]] = []  # kept in memory too; handy for tests/inspection
        if self._path:
            self._path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, **event: Any) -> dict[str, Any]:
        event = {"ts": round(time.time(), 3), **event}
        line = json.dumps(event, ensure_ascii=False, default=str)
        with self._lock:
            self.events.append(event)
            if self._path:
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        return event
