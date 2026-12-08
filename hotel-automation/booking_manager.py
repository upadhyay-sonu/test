"""Booking state management, comment requirement parsing, and stale-report merging."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
from typing import Any, Optional

from llm_helper import OptionalLLMClient
from room_manager import normalize_room_type, parse_room_int
from time_utils import parse_hotel_time

logger = logging.getLogger("hotel_automation.bookings")

_NEGATED_STEP_FREE_RE = re.compile(
    r"\b(?:no|not|don't|do not|doesn't)\s+(?:need\s+)?(?:step[- ]?free|wheelchair|ground floor)\b",
    re.IGNORECASE,
)
_STEP_FREE_RE = re.compile(
    r"\b(?:step[- ]?free|wheelchair|mobility|no\s+stairs|avoid\s+stairs|cannot\s+(?:use|climb)\s+stairs|"
    r"ground\s+floor|floor\s*1\b|1st\s+floor|first\s+floor|accessible\s+room|disabled|walker|crutches|"
    r"stroller|pram|knee\s+injury|broken\s+leg|elderly)\b",
    re.IGNORECASE,
)
_QUIET_RE = re.compile(r"\b(?:quiet|peaceful|away\s+from\s+(?:elevator|lift|street|noise)|light\s+sleeper)\b", re.IGNORECASE)
_HIGH_FLOOR_RE = re.compile(
    r"\b(?:high\s+floor|top\s+floor|upper\s+floor|floor\s*3\s*(?:or\s*higher|\+|and\s*above)|"
    r"3rd\s+floor\s+or\s+higher|third\s+floor\s+or\s+higher|above\s+(?:the\s+)?(?:2nd|second)\s+floor)\b",
    re.IGNORECASE,
)
_LOW_FLOOR_RE = re.compile(
    r"\b(?:low\s+floor|lower\s+floor|scared\s+of\s+heights|afraid\s+of\s+heights|"
    r"nothing\s+above\s+(?:the\s+)?(?:2nd|second)\s+floor|floor\s*2\s+or\s+lower|below\s+(?:the\s+)?(?:3rd|third)\s+floor)\b",
    re.IGNORECASE,
)
_MIN_FLOOR_EXPLICIT_RE = re.compile(
    r"\bfloor\s*(\d)\s*(?:or\s*higher|\+|and\s*above)\b|\babove\s+(?:the\s+)?(\d)(?:st|nd|rd|th)?\s+floor\b",
    re.IGNORECASE,
)
_MAX_FLOOR_EXPLICIT_RE = re.compile(
    r"\b(?:nothing\s+above|no\s+higher\s+than)\s+(?:the\s+)?(1|2|3|4|first|second|third|fourth)\s+floor\b|"
    r"\bfloor\s*(1|2|3|4)\s+or\s+lower\b",
    re.IGNORECASE,
)
_FLOOR_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_CRIB_RE = re.compile(r"\b(?:crib|cot|baby\s+bed|toddler|infant|extra\s+bed)\b", re.IGNORECASE)
_LATE_ARRIVAL_RE = re.compile(r"\b(?:late\s+arrival|arriving\s+late|delayed\s+flight|late\s+check[- ]?in)\b", re.IGNORECASE)
_EARLY_CHECKIN_RE = re.compile(r"\b(?:early\s+check[- ]?in|arriving\s*early|early\s+arrival)\b", re.IGNORECASE)
_UPGRADE_PREF_RE = re.compile(
    r"\b(?:bigger\s+(?:room|bed)|larger\s+(?:room|bed)|spacious|upgrade|double\s+bed|"
    r"joining\s+me|extra\s+person|two\s+of\s+us|more\s+space)\b",
    re.IGNORECASE,
)
_ALLERGY_RE = re.compile(r"\b(?:allerg|hypoallergenic|feather[- ]?free|dust)\b", re.IGNORECASE)


def parse_booking_comment(
    comment: Optional[str],
    llm_client: Optional[OptionalLLMClient] = None,
) -> dict[str, Any]:
    """Extract structured constraints and soft preferences from booking comments."""
    text = (comment or "").strip()
    prefs: dict[str, Any] = {
        "step_free": False,
        "quiet": False,
        "high_floor": False,
        "low_floor": False,
        "min_floor": None,
        "max_floor": None,
        "needs_crib": False,
        "late_arrival": False,
        "early_checkin": False,
        "wants_spacious": False,
        "allergy": False,
        "raw_comment": text,
    }
    if not text:
        return prefs

    if _STEP_FREE_RE.search(text) and not _NEGATED_STEP_FREE_RE.search(text):
        prefs["step_free"] = True
    if _QUIET_RE.search(text):
        prefs["quiet"] = True
    if _HIGH_FLOOR_RE.search(text):
        prefs["high_floor"] = True
        prefs["min_floor"] = 3
    if _LOW_FLOOR_RE.search(text):
        prefs["low_floor"] = True
        if "heights" in text.lower() or "second floor" in text.lower() or "2nd floor" in text.lower():
            prefs["max_floor"] = 2

    m_min = _MIN_FLOOR_EXPLICIT_RE.search(text)
    if m_min:
        if m_min.group(1):
            prefs["min_floor"] = int(m_min.group(1))
        elif m_min.group(2):
            prefs["min_floor"] = int(m_min.group(2)) + 1

    m_max = _MAX_FLOOR_EXPLICIT_RE.search(text)
    if m_max:
        tok = (m_max.group(1) or m_max.group(2) or "").lower()
        if tok.isdigit():
            prefs["max_floor"] = int(tok)
        elif tok in _FLOOR_WORDS:
            prefs["max_floor"] = _FLOOR_WORDS[tok]
    if _CRIB_RE.search(text):
        prefs["needs_crib"] = True
    if _LATE_ARRIVAL_RE.search(text):
        prefs["late_arrival"] = True
    if _EARLY_CHECKIN_RE.search(text):
        prefs["early_checkin"] = True
    if _UPGRADE_PREF_RE.search(text):
        prefs["wants_spacious"] = True
    if _ALLERGY_RE.search(text):
        prefs["allergy"] = True

    if llm_client and llm_client.enabled:
        llm_out = llm_client.analyze_booking_comment(text)
        if isinstance(llm_out, dict):
            for key in ("step_free", "quiet", "high_floor", "low_floor", "early_checkin", "late_arrival", "needs_crib"):
                if llm_out.get(key) is True:
                    # Only allow LLM to add step_free if not explicitly negated
                    if key == "step_free" and _NEGATED_STEP_FREE_RE.search(text):
                        continue
                    prefs[key] = True

    return prefs


@dataclass
class BookingState:
    """Normalized representation of a hotel booking."""

    booking_id: str
    guest: str
    room_type: str
    children: int = 0
    step_free: bool = False
    nights: int = 1
    status: str = "confirmed"
    room: Optional[int] = None
    comment: str = ""
    arrival_time: Optional[datetime] = None
    checkout_due: Optional[datetime] = None

    # Real-time lifecycle tracking
    arrived: bool = False
    arrived_at: Optional[datetime] = None
    checked_out: bool = False
    cancelled: bool = False
    preferences: dict[str, Any] = field(default_factory=dict)
    last_event_at: Optional[datetime] = None
    last_assign_attempt_at: Optional[datetime] = None
    preassign_blocked_until_arrival: bool = False
    relocation_required: bool = False

    @property
    def effective_step_free(self) -> bool:
        return bool(self.step_free or self.preferences.get("step_free"))

    @property
    def required_room_type(self) -> str:
        base = normalize_room_type(self.room_type)
        if self.preferences.get("wants_spacious"):
            if base == "single":
                return "double"
            if base == "double" and "family" in self.comment.lower():
                return "family"
        return base

    @property
    def is_terminal(self) -> bool:
        norm_status = self.status.lower()
        return self.cancelled or self.checked_out or norm_status in ("cancelled", "canceled", "checked_out", "completed", "no_show")

    @property
    def is_checked_in(self) -> bool:
        norm_status = self.status.lower()
        return (not self.is_terminal) and (self.room is not None and (self.arrived or norm_status in ("checked_in", "occupied", "in_house")))

    @property
    def is_active_unassigned(self) -> bool:
        return (not self.is_terminal) and (self.room is None)

    def estimated_checkout(self, now: datetime) -> datetime:
        if self.checkout_due is not None:
            return self.checkout_due
        base = self.arrival_time or now
        return base + timedelta(days=max(1, self.nights))


class BookingManager:
    """Maintains authoritative booking state by merging GET /bookings and real-time events."""

    def __init__(self, llm_client: Optional[OptionalLLMClient] = None) -> None:
        self._bookings: dict[str, BookingState] = {}
        self._llm = llm_client

    @property
    def bookings(self) -> dict[str, BookingState]:
        return self._bookings

    def reset(self) -> None:
        """Clear booking state for a fresh hotel session."""
        self._bookings.clear()

    def get(self, booking_id: str) -> Optional[BookingState]:
        return self._bookings.get(str(booking_id))

    def all_bookings(self) -> list[BookingState]:
        return list(self._bookings.values())

    def active_bookings(self) -> list[BookingState]:
        return [b for b in self._bookings.values() if not b.is_terminal]

    def occupied_room_numbers(self) -> set[int]:
        return {
            b.room
            for b in self._bookings.values()
            if not b.is_terminal and b.room is not None
        }

    def find_by_room(self, room_number: int) -> list[BookingState]:
        target = int(room_number)
        return [
            b
            for b in self._bookings.values()
            if not b.is_terminal and b.room == target
        ]

    def find_by_guest(self, guest_name: str) -> Optional[BookingState]:
        needle = guest_name.strip().lower()
        if not needle:
            return None
        for b in self._bookings.values():
            if not b.is_terminal and b.guest.strip().lower() == needle:
                return b
        return None

    def _parse_and_build(
        self,
        raw: dict[str, Any],
        now: datetime,
        existing: Optional[BookingState] = None,
        from_realtime_event: bool = False,
        event_time: Optional[datetime] = None,
    ) -> Optional[BookingState]:
        bid = raw.get("booking_id") or raw.get("id")
        if not bid:
            return None
        bid_str = str(bid)

        guest = str(raw.get("guest") or (existing.guest if existing else "Guest")).strip()
        room_type = normalize_room_type(raw.get("room_type") or (existing.room_type if existing else "single"))

        children_raw = raw.get("children", existing.children if existing else 0)
        try:
            children = int(children_raw or 0)
        except (TypeError, ValueError):
            children = 0

        step_free = bool(raw.get("step_free", existing.step_free if existing else False))
        nights_raw = raw.get("nights", existing.nights if existing else 1)
        try:
            nights = max(1, int(nights_raw or 1))
        except (TypeError, ValueError):
            nights = 1

        status = str(raw.get("status") or (existing.status if existing else "confirmed")).strip().lower()
        room = parse_room_int(raw["room"]) if "room" in raw else (existing.room if existing else None)
        comment = str(raw.get("comment") if raw.get("comment") is not None else (existing.comment if existing else "")).strip()

        arrival_time = (
            parse_hotel_time(raw.get("arrival_time"), reference=now)
            if "arrival_time" in raw and raw.get("arrival_time") is not None
            else (existing.arrival_time if existing else None)
        )
        checkout_due = (
            parse_hotel_time(raw.get("checkout_due"), reference=now, allow_rollover=True)
            if "checkout_due" in raw and raw.get("checkout_due") is not None
            else (existing.checkout_due if existing else None)
        )

        # Protect real-time event & /rooms state from stale hourly GET /bookings snapshot
        if existing is not None and not from_realtime_event:
            if existing.cancelled and status not in ("cancelled", "canceled"):
                status = "cancelled"
            if existing.checked_out and status not in ("checked_out", "completed"):
                status = "checked_out"
            if existing.arrived and status in ("confirmed", "booked", "pending", "expected"):
                status = "arrived"
            if existing.room is not None and not existing.checked_out and not existing.cancelled:
                within_hourly_lag = (
                    existing.last_event_at is not None
                    and (now - existing.last_event_at) < timedelta(minutes=90)
                )
                if room is None and (within_hourly_lag or existing.arrived):
                    room = existing.room
                elif room != existing.room and within_hourly_lag:
                    # Preserve real-time relocation over stale hourly report
                    room = existing.room

        prefs = (
            existing.preferences
            if existing is not None and existing.comment == comment and existing.preferences
            else parse_booking_comment(comment, self._llm)
        )

        state = existing or BookingState(booking_id=bid_str, guest=guest, room_type=room_type)
        state.guest = guest
        state.room_type = room_type
        state.children = children
        state.step_free = step_free
        state.nights = nights
        state.status = status
        state.room = room
        state.comment = comment
        state.arrival_time = arrival_time
        state.checkout_due = checkout_due
        state.preferences = prefs

        if status in ("cancelled", "canceled"):
            state.cancelled = True
        if status in ("checked_out", "completed"):
            state.checked_out = True
        if status in ("arrived", "checked_in", "in_house", "waiting"):
            state.arrived = True
            state.preassign_blocked_until_arrival = False

        if from_realtime_event:
            state.last_event_at = event_time or now

        return state

    def sync_from_api(
        self,
        raw_bookings: list[dict[str, Any]],
        now: datetime,
        room_occupants: Optional[dict[str, int]] = None,
    ) -> None:
        """Reconcile GET /bookings snapshot while preserving newer real-time event & /rooms truth."""
        occ_map = room_occupants or {}
        for item in raw_bookings:
            bid = item.get("booking_id") or item.get("id")
            if not bid:
                continue
            bid_str = str(bid)
            existing = self._bookings.get(bid_str)
            updated = self._parse_and_build(item, now=now, existing=existing, from_realtime_event=False)
            if updated is not None:
                # Real-time GET /rooms occupied_by is authoritative over stale hourly /bookings
                if bid_str in occ_map and not updated.checked_out and not updated.cancelled:
                    updated.room = occ_map[bid_str]
                    updated.arrived = True
                    updated.preassign_blocked_until_arrival = False
                    if updated.status in ("confirmed", "booked", "pending", "expected"):
                        updated.status = "in_house"
                self._bookings[bid_str] = updated

    def handle_booking_created(self, data: dict[str, Any], event_time: datetime) -> Optional[BookingState]:
        payload = data.get("booking") if isinstance(data.get("booking"), dict) else data
        bid = payload.get("booking_id") or payload.get("id")
        if not bid:
            return None
        existing = self._bookings.get(str(bid))
        state = self._parse_and_build(payload, now=event_time, existing=existing, from_realtime_event=True, event_time=event_time)
        if state is not None:
            self._bookings[state.booking_id] = state
        return state

    def handle_booking_changed(self, data: dict[str, Any], event_time: datetime) -> Optional[BookingState]:
        payload = data.get("booking") if isinstance(data.get("booking"), dict) else data
        bid = payload.get("booking_id") or payload.get("id") or data.get("booking_id")
        if not bid:
            return None
        existing = self._bookings.get(str(bid))
        prev_room = existing.room if existing else None
        prev_type = existing.required_room_type if existing else None
        prev_sf = existing.effective_step_free if existing else False

        state = self._parse_and_build(payload, now=event_time, existing=existing, from_realtime_event=True, event_time=event_time)
        if state is None:
            return None

        # If requirements changed while assigned to an incompatible room, flag relocation
        if prev_room is not None and state.room == prev_room:
            if state.required_room_type != prev_type or state.effective_step_free != prev_sf:
                state.relocation_required = True
        self._bookings[state.booking_id] = state
        return state

    def handle_booking_cancelled(self, data: dict[str, Any], event_time: datetime) -> Optional[BookingState]:
        bid = data.get("booking_id") or data.get("id")
        if not bid and isinstance(data.get("booking"), dict):
            bid = data["booking"].get("booking_id")
        if not bid:
            return None
        bid_str = str(bid)
        state = self._bookings.get(bid_str)
        if state is None:
            state = BookingState(booking_id=bid_str, guest=str(data.get("guest") or "Guest"), room_type="single")
            self._bookings[bid_str] = state
        state.status = "cancelled"
        state.cancelled = True
        state.last_event_at = event_time
        return state

    def handle_guest_arrived(self, data: dict[str, Any], event_time: datetime) -> Optional[BookingState]:
        payload = data.get("booking") if isinstance(data.get("booking"), dict) else data
        bid = payload.get("booking_id") or data.get("booking_id") or payload.get("id")
        if not bid:
            return None
        bid_str = str(bid)
        existing = self._bookings.get(bid_str)
        if existing is None:
            existing = self._parse_and_build(payload, now=event_time, existing=None, from_realtime_event=True, event_time=event_time)
        elif payload:
            existing = self._parse_and_build(payload, now=event_time, existing=existing, from_realtime_event=True, event_time=event_time)

        if existing is None:
            return None
        existing.arrived = True
        existing.arrived_at = existing.arrived_at or event_time
        existing.preassign_blocked_until_arrival = False
        if existing.status in ("confirmed", "booked", "pending"):
            existing.status = "arrived"
        existing.last_event_at = event_time
        self._bookings[bid_str] = existing
        return existing

    def handle_guest_checked_out(self, data: dict[str, Any], event_time: datetime) -> tuple[Optional[BookingState], Optional[int]]:
        bid = data.get("booking_id") or data.get("id")
        room_num = parse_room_int(data.get("room"))
        state = self._bookings.get(str(bid)) if bid else None
        if state is None and room_num is not None:
            matches = self.find_by_room(room_num)
            state = matches[0] if matches else None

        if state is not None:
            if room_num is None:
                room_num = state.room
            state.status = "checked_out"
            state.checked_out = True
            state.last_event_at = event_time
        return state, room_num

    def mark_assigned(self, booking_id: str, room_number: int, now: datetime) -> None:
        state = self._bookings.get(str(booking_id))
        if state is None:
            return
        state.room = int(room_number)
        state.relocation_required = False
        state.last_assign_attempt_at = now
        state.last_event_at = now
        if state.arrived and state.status in ("confirmed", "booked", "pending", "arrived"):
            state.status = "checked_in"

    def bookings_needing_room(self, now: datetime, lookahead_minutes: int = 15) -> list[BookingState]:
        """Return bookings that need room assignment or relocation, sorted by urgency."""
        window = now + timedelta(minutes=lookahead_minutes)
        candidates: list[tuple[int, datetime, BookingState]] = []

        for b in self._bookings.values():
            if b.is_terminal:
                continue
            needs_assignment = (b.room is None) or b.relocation_required
            if not needs_assignment:
                continue

            if b.relocation_required:
                urgency_tier = 0
                ref_time = now
            elif b.arrived or b.status in ("arrived", "waiting"):
                urgency_tier = 1
                ref_time = b.arrived_at or b.arrival_time or now
            elif lookahead_minutes > 0 and not b.preassign_blocked_until_arrival and b.arrival_time is not None and b.arrival_time <= window:
                urgency_tier = 2
                ref_time = b.arrival_time
            else:
                continue

            # Tie-break within tier: step_free and family first so they claim scarce rooms before singles
            candidates.append((urgency_tier, ref_time, b))

        candidates.sort(
            key=lambda item: (
                item[0],
                item[1],
                0 if item[2].effective_step_free else 1,
                -{"single": 1, "double": 2, "family": 3}.get(item[2].required_room_type, 1),
                item[2].booking_id,
            )
        )
        return [item[2] for item in candidates]
