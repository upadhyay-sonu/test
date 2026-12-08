"""Structured logging, audit trail, and live activity buffer."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from threading import Lock
from typing import Any, Deque, Optional


@dataclass
class ActivityEntry:
    """Single human-readable operational log item for live terminal display."""

    timestamp: str
    hotel_time: str
    level: str
    category: str
    message: str
    details: Optional[dict[str, Any]] = None


class ActivityFeed:
    """Thread-safe bounded activity feed and JSONL decision audit writer."""

    def __init__(self, log_dir: Path, max_entries: int = 100) -> None:
        self._lock = Lock()
        self._entries: Deque[ActivityEntry] = deque(maxlen=max_entries)
        self._warnings: Deque[ActivityEntry] = deque(maxlen=30)
        self._log_dir = log_dir
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._audit_path = self._log_dir / "audit_events.jsonl"

    def record(
        self,
        level: str,
        category: str,
        message: str,
        hotel_time: str = "--:--:--",
        details: Optional[dict[str, Any]] = None,
    ) -> ActivityEntry:
        entry = ActivityEntry(
            timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            hotel_time=hotel_time,
            level=level.upper(),
            category=category,
            message=message,
            details=details,
        )
        with self._lock:
            self._entries.append(entry)
            if level.upper() in ("WARNING", "ERROR", "CRITICAL"):
                self._warnings.append(entry)
            try:
                with self._audit_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
            except OSError:
                pass
        return entry

    def recent(self, limit: int = 12) -> list[ActivityEntry]:
        with self._lock:
            items = list(self._entries)
        return items[-limit:]

    def recent_warnings(self, limit: int = 6) -> list[ActivityEntry]:
        with self._lock:
            items = list(self._warnings)
        return items[-limit:]


def setup_logging(log_dir: Path, log_level: str = "INFO", console_output: bool = False) -> logging.Logger:
    """Configure root application logger with rotating-friendly file output."""
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("hotel_automation")
    logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(log_dir / "hotel_automation.log", encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if console_output:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    return logger
