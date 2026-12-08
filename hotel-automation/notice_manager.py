"""Dynamic plain-English operational notice parser and execution engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
from typing import Any, Optional

from api_client import ClientRejectedError, HotelApiClient, HotelApiError, UncertainPostError
from booking_manager import BookingManager, BookingState
from config import HotelConfig
from llm_helper import OptionalLLMClient
from logger import ActivityFeed
from maintenance_manager import MaintenanceManager
from room_manager import RoomManager, RoomState, parse_room_int
from time_utils import format_hhmm, parse_hotel_time

logger = logging.getLogger("hotel_automation.notices")

_WORD_NUMBERS: dict[str, int] = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "twelve": 12,
    "half": 0,  # handled with 'half an hour'
}

_ROOM_RANGE_RE = re.compile(r"\b([1-9]\d{2})\s*(?:-|to|through)\s*([1-9]\d{2})\b", re.IGNORECASE)
_ROOM_NUM_RE = re.compile(r"\b(?:room|rm|#)?\s*([1-9]\d{2})\b", re.IGNORECASE)
_FLOOR_WORD_MAP = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "1st": 1,
    "2nd": 2,
    "3rd": 3,
    "4th": 4,
    "5th": 5,
}
_FLOOR_MENTION_RE = re.compile(
    r"\b(?:(?:floor|level)\s*([1-9])|([1-9])(?:st|nd|rd|th)\s+floor|(first|second|third|fourth|fifth)\s+floor)\b",
    re.IGNORECASE,
)
_FLOOR_PAIR_RE = re.compile(r"\bfloors?\s*([1-9])\s*(?:and|&|,)\s*([1-9])\b", re.IGNORECASE)
_FLOOR_RANGE_RE = re.compile(r"\bfloors?\s*([1-9])\s*(?:-|to|through)\s*([1-9])\b", re.IGNORECASE)

_ABOVE_EXPLICIT_RE = re.compile(
    r"\b(?:above|higher\s+than)\s+(?:the\s+)?(?:(?:floor|level)\s*([1-9])|([1-9])(?:st|nd|rd|th)\s+floor|(first|second|third|fourth|fifth)\s+floor)\b",
    re.IGNORECASE,
)
_BELOW_EXPLICIT_RE = re.compile(
    r"\b(?:below|under|lower\s+than)\s+(?:the\s+)?(?:(?:floor|level)\s*([1-9])|([1-9])(?:st|nd|rd|th)\s+floor|(first|second|third|fourth|fifth)\s+floor)\b",
    re.IGNORECASE,
)
_INCLUSIVE_ABOVE_RE = re.compile(
    r"\b(?:(?:floor|level)\s*([1-9])|([1-9])(?:st|nd|rd|th)\s+floor|(first|second|third|fourth|fifth)\s+floor)\s*(?:and\s+above|or\s+higher|\+|upwards?)\b",
    re.IGNORECASE,
)
_INCLUSIVE_BELOW_RE = re.compile(
    r"\b(?:(?:floor|level)\s*([1-9])|([1-9])(?:st|nd|rd|th)\s+floor|(first|second|third|fourth|fifth)\s+floor)\s*(?:and\s+below|or\s+lower|downwards?)\b",
    re.IGNORECASE,
)
_ANAPHORIC_ABOVE_RE = re.compile(
    r"\b(?:above|higher\s+than)\s+(?:that|this|the\s+affected|the\s+stuck|the\s+blocked)\s+(?:floor|level)\b",
    re.IGNORECASE,
)
_ANAPHORIC_BELOW_RE = re.compile(
    r"\b(?:below|under|lower\s+than)\s+(?:that|this|the\s+affected|the\s+stuck|the\s+blocked)\s+(?:floor|level)\b",
    re.IGNORECASE,
)
_UNTIL_TOMORROW_RE = re.compile(
    r"\b(?:until\s+(?:it\s+is\s+)?(?:fixed|repaired|cleared)?\s*tomorrow|tomorrow|rest\s+of\s+(?:the\s+)?day|all\s+day|end\s+of\s+(?:the\s+)?day)\b",
    re.IGNORECASE,
)
_UNTIL_FIXED_CLAUSE_RE = re.compile(
    r"\buntil\s+(?:it\s+is\s+|they\s+are\s+)?(?:fixed|repaired)\b[^.,;]*",
    re.IGNORECASE,
)

_DEADLINE_TIME_RE = re.compile(
    r"\b(?:by|before|at|starting\s+at|from)\s+(\d{1,2}:\d{2}(?:\s*(?:am|pm))?|\d{1,2}\s*(?:am|pm))\b",
    re.IGNORECASE,
)
_DEADLINE_REL_RE = re.compile(
    r"\b(?:within|in)\s+(half\s+an\s+hour|an?\s+hour|\d+|one|two|three|four|five|six|ten|fifteen|twenty|thirty|forty[- ]five|sixty)\s*(hours?|hrs?|hr|minutes?|mins?|min)?\b",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(
    r"\bfor\s+(half\s+an\s+hour|an?\s+hour|\d+|one|two|three|four|five|six|eight|twelve)\s*(hours?|hrs?|hr|minutes?|mins?|min)?\b",
    re.IGNORECASE,
)
_BETWEEN_RE = re.compile(
    r"\b(?:between|from)\s+(\d{1,2}:\d{2}(?:\s*(?:am|pm))?)\s+(?:and|to|until|till|-)\s+(\d{1,2}:\d{2}(?:\s*(?:am|pm))?)\b",
    re.IGNORECASE,
)
_UNTIL_RE = re.compile(
    r"\b(?:until|till)\s+(\d{1,2}:\d{2}(?:\s*(?:am|pm))?|\d{1,2}\s*(?:am|pm))\b",
    re.IGNORECASE,
)

_EMPTY_RE = re.compile(
    r"\b(?:empty|vacant|vacated|evacuat(?:e|ed)|clear(?:ed)?|unoccupied|no\s+guests|nobody\s+can\s+stay|"
    r"cannot\s+stay|can(?:'t|not)\s+stay|moved|relocat(?:e|ed)|"
    r"inspector|inspection|fumigat|pest\s*control|quarantine|closed|out\s+of\s+service|off[- ]?limits)\b",
    re.IGNORECASE,
)
_CLEAN_RE = re.compile(r"\b(?:clean(?:ed)?|sanitiz(?:e|ed)|spotless|inspection|inspector|vip)\b", re.IGNORECASE)
_REPAIR_RE = re.compile(r"\b(?:repair(?:ed)?|fix(?:ed)?|broken|fault(?:y)?|hazard|maintenance\s+work)\b", re.IGNORECASE)


def _match_floor_groups(m: re.Match[str]) -> Optional[int]:
    if m.group(1):
        return int(m.group(1))
    if m.group(2):
        return int(m.group(2))
    if m.group(3):
        return _FLOOR_WORD_MAP.get(m.group(3).lower())
    return None


def _parse_num_token(token: str) -> Optional[float]:
    t = token.strip().lower()
    if "half" in t:
        return 0.5
    if t in ("an hour", "a hour"):
        return 1.0
    if t.isdigit():
        return float(t)
    if t in _WORD_NUMBERS:
        return float(_WORD_NUMBERS[t])
    special = {"fifteen": 15, "twenty": 20, "thirty": 30, "forty-five": 45, "forty five": 45, "sixty": 60}
    return float(special[t]) if t in special else None


@dataclass
class OperationalNotice:
    """Parsed operational notice with enforcement lifecycle."""

    notice_id: str
    raw_text: str
    issued_at: datetime
    affected_rooms: set[int]
    deadline: datetime
    restriction_end: datetime
    must_be_empty: bool = True
    must_be_clean: bool = False
    must_be_repaired: bool = False
    completed_prep: bool = False
    verified_before_deadline: bool = False
    escalated_insufficient_rooms: bool = False
    relocated_bookings: dict[str, tuple[int, int]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def is_active_at(self, t: datetime) -> bool:
        return t < self.restriction_end

    def blocks_window(self, start: datetime, end: Optional[datetime]) -> bool:
        """Return True if a stay [start, end] overlaps the notice restriction window."""
        if end is None:
            return start < self.restriction_end
        # Blocks if stay hasn't ended before notice deadline (with 30m buffer for cleaning)
        prep_start = self.deadline - timedelta(minutes=30 if self.must_be_clean else 5)
        return start < self.restriction_end and end > prep_start


class NoticeManager:
    """Parses plain-English operational notices and safely relocates/cleans/restricts rooms."""

    def __init__(
        self,
        config: HotelConfig,
        api_client: HotelApiClient,
        room_manager: RoomManager,
        booking_manager: BookingManager,
        maintenance_manager: MaintenanceManager,
        llm_client: Optional[OptionalLLMClient] = None,
        activity_feed: Optional[ActivityFeed] = None,
    ) -> None:
        self._config = config
        self._api = api_client
        self._rooms = room_manager
        self._bookings = booking_manager
        self._maintenance = maintenance_manager
        self._llm = llm_client
        self._feed = activity_feed

        self._notices: dict[str, OperationalNotice] = {}
        self.relocations_completed: int = 0
        self.notices_verified_on_time: int = 0
        self.notices_missed: int = 0
        self.escalations_triggered: int = 0

    @property
    def notices(self) -> dict[str, OperationalNotice]:
        return self._notices

    def reset(self) -> None:
        """Clear operational notices and counters for a fresh hotel session."""
        self._notices.clear()
        self.relocations_completed = 0
        self.notices_verified_on_time = 0
        self.notices_missed = 0
        self.escalations_triggered = 0

    def _known_floors(self) -> list[int]:
        floors = sorted({r.floor for r in self._rooms.all_rooms()})
        return floors if floors else [1, 2, 3, 4]

    def _rooms_on_floors(self, floors: set[int]) -> set[int]:
        all_rooms = self._rooms.all_rooms()
        if all_rooms:
            return {r.room for r in all_rooms if r.floor in floors}
        result: set[int] = set()
        for f in floors:
            for idx in range(1, 6):
                result.add(f * 100 + idx)
        return result

    def parse_notice_text(
        self,
        notice_id: str,
        raw_text: str,
        issued_at: datetime,
    ) -> OperationalNotice:
        """Parse rooms, relative floors, deadline, duration, and operational constraints dynamically."""
        known_rooms = self._rooms.known_room_numbers()
        known_floors = self._known_floors()
        affected: set[int] = set()

        # 1. Explicit ranges like 201-203
        for m in _ROOM_RANGE_RE.finditer(raw_text):
            start_r, end_r = int(m.group(1)), int(m.group(2))
            if start_r <= end_r and (end_r - start_r) <= 20:
                for r in range(start_r, end_r + 1):
                    if not known_rooms or r in known_rooms:
                        affected.add(r)

        # 2. Individual 3-digit room numbers (e.g. 205, 303)
        for m in _ROOM_NUM_RE.finditer(raw_text):
            r = int(m.group(1))
            if not known_rooms or r in known_rooms:
                affected.add(r)

        # 3. Floor targeting (explicit, ranges, and relative "above/below that floor")
        floor_mentions: list[tuple[int, int, int]] = []
        for m in _FLOOR_MENTION_RE.finditer(raw_text):
            fl = _match_floor_groups(m)
            if fl is not None:
                floor_mentions.append((m.start(), m.end(), fl))

        affected_floors: set[int] = set()
        anchor_spans: set[tuple[int, int]] = set()
        anchor_floors_only: set[int] = set()

        for m in _INCLUSIVE_ABOVE_RE.finditer(raw_text):
            fl = _match_floor_groups(m)
            if fl is not None:
                affected_floors.update(f for f in known_floors if f >= fl)
                anchor_spans.add((m.start(), m.end()))

        for m in _INCLUSIVE_BELOW_RE.finditer(raw_text):
            fl = _match_floor_groups(m)
            if fl is not None:
                affected_floors.update(f for f in known_floors if f <= fl)
                anchor_spans.add((m.start(), m.end()))

        for m in _ABOVE_EXPLICIT_RE.finditer(raw_text):
            fl = _match_floor_groups(m)
            if fl is not None:
                affected_floors.update(f for f in known_floors if f > fl)
                anchor_spans.add((m.start(), m.end()))
                anchor_floors_only.add(fl)

        for m in _BELOW_EXPLICIT_RE.finditer(raw_text):
            fl = _match_floor_groups(m)
            if fl is not None:
                affected_floors.update(f for f in known_floors if f < fl)
                anchor_spans.add((m.start(), m.end()))
                anchor_floors_only.add(fl)

        for m in _ANAPHORIC_ABOVE_RE.finditer(raw_text):
            preceding = [fl for _, end_pos, fl in floor_mentions if end_pos <= m.start()]
            if preceding:
                ref_fl = preceding[-1]
                affected_floors.update(f for f in known_floors if f > ref_fl)
                anchor_floors_only.add(ref_fl)

        for m in _ANAPHORIC_BELOW_RE.finditer(raw_text):
            preceding = [fl for _, end_pos, fl in floor_mentions if end_pos <= m.start()]
            if preceding:
                ref_fl = preceding[-1]
                affected_floors.update(f for f in known_floors if f < ref_fl)
                anchor_floors_only.add(ref_fl)

        for m in _FLOOR_RANGE_RE.finditer(raw_text):
            f_start, f_end = int(m.group(1)), int(m.group(2))
            if f_start <= f_end:
                affected_floors.update(f for f in known_floors if f_start <= f <= f_end)

        for m in _FLOOR_PAIR_RE.finditer(raw_text):
            affected_floors.add(int(m.group(1)))
            affected_floors.add(int(m.group(2)))

        # Direct floor mentions that were NOT solely anchors for an above/below modifier
        for start_pos, end_pos, fl in floor_mentions:
            inside_modifier = any(s <= start_pos and end_pos <= e for s, e in anchor_spans)
            if inside_modifier or fl in anchor_floors_only:
                continue
            affected_floors.add(fl)

        if affected_floors:
            affected.update(self._rooms_on_floors(affected_floors))

        if "all rooms" in raw_text.lower() or "entire hotel" in raw_text.lower():
            affected.update(known_rooms or self._rooms_on_floors(set(known_floors)))

        # 4. Deadline and duration
        deadline: Optional[datetime] = None
        restriction_end: Optional[datetime] = None

        m_between = _BETWEEN_RE.search(raw_text)
        if m_between:
            deadline = parse_hotel_time(m_between.group(1), reference=issued_at, allow_rollover=True)
            restriction_end = parse_hotel_time(m_between.group(2), reference=issued_at, allow_rollover=True)

        if deadline is None:
            m_dl = _DEADLINE_TIME_RE.search(raw_text)
            if m_dl:
                deadline = parse_hotel_time(m_dl.group(1), reference=issued_at, allow_rollover=True)

        if deadline is None:
            m_rel = _DEADLINE_REL_RE.search(raw_text)
            if m_rel:
                num_val = _parse_num_token(m_rel.group(1))
                unit = (m_rel.group(2) or "hours" if "hour" in m_rel.group(1).lower() else (m_rel.group(2) or "minutes")).lower()
                if num_val is not None:
                    if unit.startswith("h"):
                        deadline = issued_at + timedelta(minutes=int(num_val * 60))
                    else:
                        deadline = issued_at + timedelta(minutes=int(num_val))

        if deadline is None and any(w in raw_text.lower() for w in ("immediately", "asap", "right away", "urgent")):
            deadline = issued_at + timedelta(minutes=15)

        if deadline is None:
            deadline = issued_at + timedelta(minutes=45)

        if restriction_end is None:
            m_dur = _DURATION_RE.search(raw_text)
            if m_dur:
                num_val = _parse_num_token(m_dur.group(1))
                unit = (m_dur.group(2) or ("hours" if "hour" in m_dur.group(1).lower() else "minutes")).lower()
                if num_val is not None:
                    mins = int(num_val * 60) if unit.startswith("h") else int(num_val)
                    restriction_end = deadline + timedelta(minutes=mins)

        if restriction_end is None:
            m_until = _UNTIL_RE.search(raw_text)
            if m_until:
                parsed_until = parse_hotel_time(m_until.group(1), reference=issued_at, allow_rollover=True)
                if parsed_until is not None:
                    restriction_end = parsed_until

        if restriction_end is None and _UNTIL_TOMORROW_RE.search(raw_text):
            restriction_end = issued_at + timedelta(hours=24)

        if restriction_end is None or restriction_end <= deadline:
            restriction_end = deadline + timedelta(minutes=60)

        must_be_empty = bool(_EMPTY_RE.search(raw_text)) or True  # Notices affecting specific rooms default to restricting occupancy
        must_be_clean = bool(_CLEAN_RE.search(raw_text))
        # Do not treat "until it is fixed tomorrow" (duration clause) or hallway/door issues as room repairs
        repair_check_text = _UNTIL_FIXED_CLAUSE_RE.sub("", raw_text)
        must_be_repaired = bool(_REPAIR_RE.search(repair_check_text)) and not (
            "door" in repair_check_text.lower() and not _ROOM_NUM_RE.search(repair_check_text)
        )

        # Optional LLM verification / enhancement with strict deterministic bounds
        if self._llm and self._llm.enabled:
            llm_out = self._llm.analyze_notice(raw_text, format_hhmm(issued_at))
            if isinstance(llm_out, dict):
                if not affected and isinstance(llm_out.get("rooms"), list):
                    for r_raw in llm_out["rooms"]:
                        r_int = parse_room_int(r_raw)
                        if r_int is not None and (not known_rooms or r_int in known_rooms):
                            affected.add(r_int)
                if isinstance(llm_out.get("floors"), list) and not affected:
                    for fl in llm_out["floors"]:
                        if isinstance(fl, int):
                            affected.update(self._rooms_on_floors({fl}))
                if llm_out.get("must_be_clean") is True:
                    must_be_clean = True
                if llm_out.get("must_be_repaired") is True and not _UNTIL_TOMORROW_RE.search(raw_text):
                    must_be_repaired = True

        return OperationalNotice(
            notice_id=notice_id,
            raw_text=raw_text,
            issued_at=issued_at,
            affected_rooms=affected,
            deadline=deadline,
            restriction_end=restriction_end,
            must_be_empty=must_be_empty,
            must_be_clean=must_be_clean,
            must_be_repaired=must_be_repaired,
        )

    def ingest_event(self, data: dict[str, Any], issued_at: datetime) -> Optional[OperationalNotice]:
        notice_id = str(data.get("notice_id") or data.get("id") or data.get("_event_id") or f"notice_{int(issued_at.timestamp())}")
        if notice_id in self._notices:
            return self._notices[notice_id]

        raw_text = str(
            data.get("text")
            or data.get("message")
            or data.get("content")
            or data.get("notice")
            or data.get("description")
            or ""
        ).strip()
        if not raw_text:
            logger.warning("Empty notice event received: %s", data)
            return None

        notice = self.parse_notice_text(notice_id=notice_id, raw_text=raw_text, issued_at=issued_at)

        # Only use an explicit structured rooms field if raw_text parsing yielded no rooms;
        # never let a pre-generated room list override relative-floor text instructions.
        if not notice.affected_rooms and isinstance(data.get("rooms"), list):
            for r_raw in data["rooms"]:
                r_int = parse_room_int(r_raw)
                if r_int is not None:
                    notice.affected_rooms.add(r_int)

        self._notices[notice_id] = notice

        if notice.must_be_repaired:
            for r_num in notice.affected_rooms:
                self._maintenance.report_issue(
                    room_number=r_num,
                    reported_at=issued_at,
                    description=f"Notice {notice_id}: {raw_text[:100]}",
                    is_safety=("safety" in raw_text.lower() or "hazard" in raw_text.lower()),
                    custom_deadline=notice.deadline,
                )

        if self._feed:
            self._feed.record(
                "WARNING",
                "notice",
                f"Notice {notice_id}: rooms={sorted(notice.affected_rooms)}, due={format_hhmm(notice.deadline)}-"
                f"{format_hhmm(notice.restriction_end)}, clean={notice.must_be_clean}",
                hotel_time=format_hhmm(issued_at),
            )
        return notice

    def active_notices(self, now: datetime) -> list[OperationalNotice]:
        return [n for n in self._notices.values() if n.is_active_at(now)]

    def restricted_rooms_map(self, now: datetime) -> dict[int, datetime]:
        """Return map of room -> earliest active notice deadline."""
        result: dict[int, datetime] = {}
        for notice in self.active_notices(now):
            for r in notice.affected_rooms:
                if r not in result or notice.deadline < result[r]:
                    result[r] = notice.deadline
        return result

    def is_room_restricted(self, room_number: int, stay_until: Optional[datetime], now: Optional[datetime] = None) -> bool:
        """Check whether assigning room_number conflicts with any active notice."""
        if now is None:
            return False
        for notice in self._notices.values():
            if room_number in notice.affected_rooms and notice.is_active_at(now):
                if notice.blocks_window(now, stay_until):
                    return True
        return False

    def has_future_restriction(self, room_number: int, now: datetime) -> bool:
        return any(room_number in n.affected_rooms and n.is_active_at(now) for n in self._notices.values())

    def _find_occupant_bookings(self, room_number: int) -> list[BookingState]:
        bookings = self._bookings.find_by_room(room_number)
        if bookings:
            return bookings
        room_state = self._rooms.get(room_number)
        if room_state is not None and room_state.occupied_by:
            by_id = self._bookings.get(room_state.occupied_by)
            if by_id is not None and not by_id.is_terminal:
                return [by_id]
            by_guest = self._bookings.find_by_guest(room_state.occupied_by)
            if by_guest is not None:
                return [by_guest]
        return []

    def process_notices(self, now: datetime) -> list[str]:
        """Relocate occupants out of restricted rooms and verify readiness before deadlines."""
        actions_taken: list[str] = []
        active = sorted(self.active_notices(now), key=lambda n: n.deadline)

        for notice in active:
            restricted_set = set(self.restricted_rooms_map(now).keys())

            for room_num in sorted(notice.affected_rooms):
                room_state = self._rooms.get(room_num)
                if room_state is None:
                    continue

                # Step 1: Move guests occupying restricted rooms (only when necessary)
                occupant_bookings = self._find_occupant_bookings(room_num)
                if occupant_bookings:
                    for booking in occupant_bookings:
                        alt_room = self._rooms.find_best_room(
                            required_type=booking.required_room_type,
                            step_free=booking.effective_step_free,
                            booking_id=booking.booking_id,
                            preferences=booking.preferences,
                            upcoming_bookings=self._bookings.active_bookings(),
                            is_room_restricted=lambda r, until: self.is_room_restricted(r, until, now=now),
                            has_future_restriction=lambda r: self.has_future_restriction(r, now),
                            stay_until=booking.estimated_checkout(now),
                            exclude_rooms=restricted_set,
                            occupied_booking_rooms=self._bookings.occupied_room_numbers(),
                        )
                        if alt_room is None:
                            if not notice.escalated_insufficient_rooms:
                                notice.escalated_insufficient_rooms = True
                                self.escalations_triggered += 1
                                msg = (
                                    f"ESCALATE: No suitable clean free room to relocate {booking.guest} "
                                    f"({booking.booking_id}) from restricted room {room_num}"
                                )
                                notice.notes.append(msg)
                                logger.error(msg)
                                if self._feed:
                                    self._feed.record("CRITICAL", "notice", msg, hotel_time=format_hhmm(now))
                            continue

                        # Execute relocation via POST /assign
                        try:
                            self._api.assign_room(booking.booking_id, alt_room.room)
                        except UncertainPostError as exc:
                            logger.warning(
                                "Uncertain POST /assign relocating %s -> %d: %s",
                                booking.booking_id,
                                alt_room.room,
                                exc,
                            )
                            continue
                        except (ClientRejectedError, HotelApiError) as exc:
                            logger.warning(
                                "Failed relocating %s from %d -> %d: %s",
                                booking.booking_id,
                                room_num,
                                alt_room.room,
                                exc,
                            )
                            continue

                        # Update local state immediately so subsequent operations know room_num is empty
                        was_occupied = room_state.is_occupied
                        if was_occupied:
                            room_state.occupied_by = None
                            room_state.clean = False
                            room_state.dirty_since = room_state.dirty_since or now
                            self._rooms.mark_occupied(alt_room.room, booking.guest, booking.booking_id)
                        else:
                            self._rooms.release_reservation(room_num, booking.booking_id)
                            self._rooms.mark_reserved(alt_room.room, booking.booking_id, now)

                        self._bookings.mark_assigned(booking.booking_id, alt_room.room, now)
                        notice.relocated_bookings[booking.booking_id] = (room_num, alt_room.room)
                        self.relocations_completed += 1
                        action_msg = f"Relocated {booking.guest} ({booking.booking_id}) from {room_num} -> {alt_room.room}"
                        actions_taken.append(action_msg)
                        if self._feed:
                            self._feed.record("INFO", "notice", action_msg, hotel_time=format_hhmm(now))

                elif room_state.is_occupied:
                    # Occupied in /rooms without matching booking record -> escalate safely
                    if not notice.escalated_insufficient_rooms:
                        notice.escalated_insufficient_rooms = True
                        self.escalations_triggered += 1
                        msg = f"ESCALATE: Room {room_num} occupied by '{room_state.occupied_by}' with no booking match"
                        notice.notes.append(msg)
                        if self._feed:
                            self._feed.record("CRITICAL", "notice", msg, hotel_time=format_hhmm(now))

            # Step 2: Verify readiness before deadline
            all_ready = True
            for room_num in notice.affected_rooms:
                r = self._rooms.get(room_num)
                if r is None:
                    all_ready = False
                    continue
                if r.is_occupied or self._bookings.find_by_room(room_num):
                    all_ready = False
                if notice.must_be_clean and not r.clean:
                    all_ready = False
                if notice.must_be_repaired and r.repair_needed:
                    all_ready = False

            if all_ready and not notice.verified_before_deadline and now <= notice.deadline:
                notice.verified_before_deadline = True
                notice.completed_prep = True
                self.notices_verified_on_time += 1
                if self._feed:
                    self._feed.record(
                        "INFO",
                        "notice",
                        f"Notice {notice.notice_id} verified ready before {format_hhmm(notice.deadline)}",
                        hotel_time=format_hhmm(now),
                    )
            elif not all_ready and now > notice.deadline and not notice.completed_prep:
                if "deadline_missed_recorded" not in notice.notes:
                    notice.notes.append("deadline_missed_recorded")
                    self.notices_missed += 1

        return actions_taken

    def deadline_warnings(self, now: datetime) -> list[str]:
        warnings: list[str] = []
        for notice in self.active_notices(now):
            if notice.verified_before_deadline:
                continue
            unready_rooms: list[int] = []
            for r_num in sorted(notice.affected_rooms):
                r = self._rooms.get(r_num)
                if r is None:
                    continue
                if r.is_occupied or (notice.must_be_clean and not r.clean) or (notice.must_be_repaired and r.repair_needed):
                    unready_rooms.append(r_num)
            if unready_rooms:
                warnings.append(
                    f"Notice {notice.notice_id} due {format_hhmm(notice.deadline)}: rooms {unready_rooms} not ready"
                )
        return warnings
