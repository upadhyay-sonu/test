"""Hotel time parsing and synchronization utilities."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import re
from typing import Any, Optional

_TIME_ONLY_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")
_AMPM_TIME_RE = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*$", re.IGNORECASE)


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_hotel_time(
    value: Any,
    reference: Optional[datetime] = None,
    allow_rollover: bool = False,
) -> Optional[datetime]:
    """Parse an API timestamp, ISO string, epoch number, or HH:MM into UTC datetime.

    Args:
        value: Raw time value from API or natural-language parser.
        reference: Reference hotel datetime used to resolve time-only values like '17:08'.
        allow_rollover: If True and resolved time-only value is >12h behind reference,
            advance by one day (useful for overnight deadlines).
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value)
    if isinstance(value, (int, float)):
        # Handle seconds vs milliseconds epoch
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    # ISO-8601 handling (Python 3.11+ handles 'Z', normalize space separator too)
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return _ensure_utc(dt)
    except ValueError:
        pass

    base_date: date = (
        reference.astimezone(timezone.utc).date()
        if reference is not None
        else date(2026, 1, 1)
    )

    m = _TIME_ONLY_RE.match(text)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2))
        second = int(m.group(3) or 0)
        if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59:
            resolved = datetime.combine(base_date, time(hour, minute, second), tzinfo=timezone.utc)
            if allow_rollover and reference is not None:
                ref_utc = _ensure_utc(reference)
                if (ref_utc - resolved) > timedelta(hours=12):
                    resolved += timedelta(days=1)
            return resolved
        return None

    m_ampm = _AMPM_TIME_RE.match(text)
    if m_ampm:
        hour = int(m_ampm.group(1))
        minute = int(m_ampm.group(2) or 0)
        meridiem = m_ampm.group(3).lower()
        if 1 <= hour <= 12 and 0 <= minute <= 59:
            if meridiem == "am":
                hour = 0 if hour == 12 else hour
            else:
                hour = 12 if hour == 12 else hour + 12
            resolved = datetime.combine(base_date, time(hour, minute, 0), tzinfo=timezone.utc)
            if allow_rollover and reference is not None:
                ref_utc = _ensure_utc(reference)
                if (ref_utc - resolved) > timedelta(hours=12):
                    resolved += timedelta(days=1)
            return resolved

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return None


def format_hotel_time(dt: Optional[datetime]) -> str:
    """Format a hotel datetime concisely for logs and dashboard."""
    if dt is None:
        return "UNKNOWN"
    utc_dt = _ensure_utc(dt)
    return utc_dt.strftime("%Y-%m-%d %H:%M:%S")


def format_hhmm(dt: Optional[datetime]) -> str:
    """Format only HH:MM for compact displays."""
    if dt is None:
        return "--:--"
    return _ensure_utc(dt).strftime("%H:%M")


class HotelClock:
    """Tracks authoritative hotel_time reported by API responses."""

    def __init__(self, initial_time: Optional[datetime] = None) -> None:
        self._current: Optional[datetime] = _ensure_utc(initial_time) if initial_time else None
        self._raw: Optional[str] = None
        self._local_updated_at: Optional[datetime] = None

    def update(self, raw_hotel_time: Any) -> Optional[datetime]:
        """Update clock from an API response hotel_time field."""
        if raw_hotel_time is None:
            return self._current
        parsed = parse_hotel_time(raw_hotel_time, reference=self._current)
        if parsed is not None:
            # Guard against out-of-order stale responses moving clock slightly backward
            if self._current is None or parsed >= self._current:
                self._current = parsed
                self._raw = str(raw_hotel_time)
                self._local_updated_at = datetime.now(timezone.utc)
        return self._current

    def reset(self, raw_hotel_time: Any = None) -> Optional[datetime]:
        """Force-reset clock (e.g., when a new practice session starts)."""
        self._current = None
        self._raw = None
        self._local_updated_at = None
        if raw_hotel_time is not None:
            return self.update(raw_hotel_time)
        return None

    @property
    def now(self) -> datetime:
        """Return latest known hotel_time, falling back to UTC wall clock only before first sync."""
        if self._current is not None:
            return self._current
        return datetime.now(timezone.utc)

    @property
    def is_synced(self) -> bool:
        return self._current is not None

    @property
    def raw(self) -> Optional[str]:
        return self._raw
