"""Room state tracking, constraint validation, and scarcity-aware scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import Any, Callable, Optional

logger = logging.getLogger("hotel_automation.rooms")

ROOM_TYPE_RANK: dict[str, int] = {
    "single": 1,
    "double": 2,
    "family": 3,
}


def infer_room_type_from_number(room_number: int) -> str:
    """Determine room type from Azzurro Hotels numbering rules."""
    last_digit = int(room_number) % 10
    if last_digit in (1, 2):
        return "single"
    if last_digit in (3, 4):
        return "double"
    if last_digit == 5:
        return "family"
    return "single"


def normalize_room_type(raw_type: Any, room_number: Optional[int] = None) -> str:
    """Normalize room type string safely, falling back to room number convention."""
    if isinstance(raw_type, str):
        cleaned = raw_type.strip().lower()
        if cleaned in ROOM_TYPE_RANK:
            return cleaned
        if "fam" in cleaned or "suite" in cleaned:
            return "family"
        if "doub" in cleaned or "twin" in cleaned or "queen" in cleaned or "king" in cleaned:
            return "double"
        if "sing" in cleaned:
            return "single"
    if room_number is not None:
        return infer_room_type_from_number(room_number)
    return "single"


def parse_room_int(value: Any) -> Optional[int]:
    """Convert room identifier ('203' or 203) to integer, or None if invalid."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


@dataclass
class RoomState:
    """Authoritative combined room state (API snapshot + real-time events)."""

    room: int
    floor: int
    room_type: str
    occupied_by: Optional[str] = None
    clean: bool = True
    cleaner_inside: bool = False

    # Operational tracking
    dirty_since: Optional[datetime] = None
    cleaning_dispatched_at: Optional[datetime] = None
    cleaning_in_progress: bool = False

    repair_needed: bool = False
    repair_safety: bool = False
    repair_reason: Optional[str] = None
    repair_reported_at: Optional[datetime] = None
    repair_dispatched_at: Optional[datetime] = None
    repair_in_progress: bool = False

    reserved_for_booking_id: Optional[str] = None
    reserved_at: Optional[datetime] = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def type_rank(self) -> int:
        return ROOM_TYPE_RANK.get(self.room_type, 1)

    @property
    def is_occupied(self) -> bool:
        return bool(self.occupied_by)

    @property
    def is_cleaning(self) -> bool:
        return self.cleaner_inside or self.cleaning_in_progress


class RoomManager:
    """Manages the 20-room inventory and validates all room-level constraints."""

    def __init__(self) -> None:
        self._rooms: dict[int, RoomState] = {}

    @property
    def rooms(self) -> dict[int, RoomState]:
        return self._rooms

    def reset(self) -> None:
        """Clear cached room state for a fresh hotel session."""
        self._rooms.clear()

    def get(self, room_number: int) -> Optional[RoomState]:
        return self._rooms.get(int(room_number))

    def all_rooms(self) -> list[RoomState]:
        return [self._rooms[k] for k in sorted(self._rooms.keys())]

    def known_room_numbers(self) -> set[int]:
        return set(self._rooms.keys())

    def sync_from_api(self, raw_rooms: list[dict[str, Any]], now: datetime) -> None:
        """Reconcile room states from GET /rooms without losing local operational timers."""
        for item in raw_rooms:
            room_num = parse_room_int(item.get("room"))
            if room_num is None:
                continue

            floor = item.get("floor")
            try:
                floor_int = int(floor) if floor is not None else (room_num // 100)
            except (TypeError, ValueError):
                floor_int = room_num // 100

            room_type = normalize_room_type(item.get("type"), room_num)
            occupied_raw = item.get("occupied_by")
            occupied_by = str(occupied_raw).strip() if occupied_raw not in (None, "", False) else None
            clean = bool(item.get("clean", True))
            cleaner_inside = bool(item.get("cleaner_inside", False))

            existing = self._rooms.get(room_num)
            if existing is None:
                state = RoomState(
                    room=room_num,
                    floor=floor_int,
                    room_type=room_type,
                    occupied_by=occupied_by,
                    clean=clean,
                    cleaner_inside=cleaner_inside,
                    dirty_since=None if clean else now,
                    cleaning_in_progress=cleaner_inside,
                    extra={k: v for k, v in item.items() if k not in {"room", "floor", "type", "occupied_by", "clean", "cleaner_inside"}},
                )
                self._rooms[room_num] = state
            else:
                existing.floor = floor_int
                existing.room_type = room_type
                existing.occupied_by = occupied_by
                existing.cleaner_inside = cleaner_inside
                existing.extra = {
                    k: v
                    for k, v in item.items()
                    if k not in {"room", "floor", "type", "occupied_by", "clean", "cleaner_inside"}
                }

                # Clean transition tracking
                if not clean and existing.clean:
                    existing.dirty_since = existing.dirty_since or now
                elif clean:
                    existing.dirty_since = None
                    existing.cleaning_in_progress = False
                    existing.cleaning_dispatched_at = None

                existing.clean = clean

                if cleaner_inside:
                    existing.cleaning_in_progress = True
                elif existing.cleaning_dispatched_at is not None:
                    # Expire stale local dispatch flag if API shows not cleaning after 35 min
                    if (now - existing.cleaning_dispatched_at) > timedelta(minutes=35):
                        existing.cleaning_in_progress = False
                        existing.cleaning_dispatched_at = None

                # Clear local reservation if room is now occupied by someone else or API settled
                if existing.occupied_by is not None:
                    existing.reserved_for_booking_id = None
                    existing.reserved_at = None
                elif existing.reserved_at is not None and (now - existing.reserved_at) > timedelta(minutes=2):
                    existing.reserved_for_booking_id = None
                    existing.reserved_at = None

            # Inspect optional repair/broken fields if API includes any
            state_ref = self._rooms[room_num]
            if item.get("repair_needed") is True or item.get("broken") is True:
                if not state_ref.repair_needed:
                    state_ref.repair_needed = True
                    state_ref.repair_reported_at = state_ref.repair_reported_at or now
            if item.get("repair_inside") is True or item.get("repairing") is True:
                state_ref.repair_in_progress = True

    def mark_occupied(self, room_number: int, guest_name: str, booking_id: Optional[str] = None) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        state.occupied_by = guest_name or booking_id or "occupied"
        state.reserved_for_booking_id = booking_id
        state.reserved_at = None

    def mark_reserved(self, room_number: int, booking_id: str, now: datetime) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        state.reserved_for_booking_id = booking_id
        state.reserved_at = now

    def release_reservation(self, room_number: int, booking_id: Optional[str] = None) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        if booking_id is None or state.reserved_for_booking_id == booking_id:
            state.reserved_for_booking_id = None
            state.reserved_at = None

    def mark_checked_out(self, room_number: int, now: datetime) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        state.occupied_by = None
        state.reserved_for_booking_id = None
        state.reserved_at = None
        state.clean = False
        if state.dirty_since is None:
            state.dirty_since = now

    def mark_cleaning_dispatched(self, room_number: int, now: datetime) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        state.cleaning_in_progress = True
        state.cleaning_dispatched_at = now

    def mark_cleaning_finished(self, room_number: int) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        state.clean = True
        state.cleaner_inside = False
        state.cleaning_in_progress = False
        state.cleaning_dispatched_at = None
        state.dirty_since = None

    def mark_repair_needed(
        self,
        room_number: int,
        now: datetime,
        safety: bool = False,
        reason: str = "",
    ) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        state.repair_needed = True
        state.repair_safety = state.repair_safety or safety
        if reason:
            state.repair_reason = reason
        if state.repair_reported_at is None:
            state.repair_reported_at = now

    def mark_repair_dispatched(self, room_number: int, now: datetime) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        state.repair_in_progress = True
        state.repair_dispatched_at = now

    def mark_repair_finished(self, room_number: int) -> None:
        state = self._rooms.get(int(room_number))
        if state is None:
            return
        state.repair_needed = False
        state.repair_safety = False
        state.repair_reason = None
        state.repair_reported_at = None
        state.repair_in_progress = False
        state.repair_dispatched_at = None

    def is_room_eligible(
        self,
        room: RoomState,
        required_type: str,
        step_free: bool,
        booking_id: Optional[str] = None,
        is_room_restricted: Optional[Callable[[int, Optional[datetime]], bool]] = None,
        stay_until: Optional[datetime] = None,
        allow_minor_repair_needed: bool = False,
    ) -> tuple[bool, str]:
        """Strictly verify all hard operational rules before assigning a room."""
        if not room.clean:
            return False, "room is dirty"
        if room.is_occupied:
            return False, f"room occupied by {room.occupied_by}"
        if room.is_cleaning:
            return False, "cleaning in progress"
        if room.repair_in_progress:
            return False, "repair in progress"
        if room.repair_safety:
            return False, "unresolved safety hazard"
        if room.repair_needed and not allow_minor_repair_needed:
            return False, "pending maintenance repair"
        if room.reserved_for_booking_id and room.reserved_for_booking_id != booking_id:
            return False, f"reserved for {room.reserved_for_booking_id}"

        req_rank = ROOM_TYPE_RANK.get(normalize_room_type(required_type), 1)
        if room.type_rank < req_rank:
            return False, f"room type {room.room_type} smaller than {required_type}"

        if step_free and room.floor != 1:
            return False, "step_free guest requires floor 1"

        if is_room_restricted is not None and is_room_restricted(room.room, stay_until):
            return False, "room restricted by active notice"

        return True, "eligible"

    def find_best_room(
        self,
        required_type: str,
        step_free: bool,
        booking_id: str,
        preferences: Optional[dict[str, Any]] = None,
        upcoming_bookings: Optional[list[Any]] = None,
        is_room_restricted: Optional[Callable[[int, Optional[datetime]], bool]] = None,
        has_future_restriction: Optional[Callable[[int], bool]] = None,
        stay_until: Optional[datetime] = None,
        exclude_rooms: Optional[set[int]] = None,
        occupied_booking_rooms: Optional[set[int]] = None,
    ) -> Optional[RoomState]:
        """Select optimal clean, free, suitable room considering scarcity & preferences."""
        prefs = preferences or {}
        excluded = exclude_rooms or set()
        booked_rooms = occupied_booking_rooms or set()
        req_type = normalize_room_type(required_type)
        req_rank = ROOM_TYPE_RANK.get(req_type, 1)

        # Count upcoming unallocated demand to protect scarce floor-1 and larger rooms
        upcoming_step_free = 0
        upcoming_family = 0
        upcoming_double = 0
        for b in upcoming_bookings or []:
            if getattr(b, "booking_id", None) == booking_id:
                continue
            if getattr(b, "is_active_unassigned", False):
                if getattr(b, "effective_step_free", False):
                    upcoming_step_free += 1
                b_type = getattr(b, "required_room_type", "single")
                if b_type == "family":
                    upcoming_family += 1
                elif b_type == "double":
                    upcoming_double += 1

        candidates: list[tuple[float, int, RoomState]] = []

        # First pass avoids rooms needing minor repairs; second pass only if needed
        for allow_minor_repair in (False, True):
            for room in self.all_rooms():
                if room.room in excluded or room.room in booked_rooms:
                    continue
                ok, _ = self.is_room_eligible(
                    room=room,
                    required_type=req_type,
                    step_free=step_free,
                    booking_id=booking_id,
                    is_room_restricted=is_room_restricted,
                    stay_until=stay_until,
                    allow_minor_repair_needed=allow_minor_repair,
                )
                if not ok:
                    continue

                score = 100.0
                rank_diff = room.type_rank - req_rank
                if rank_diff == 0:
                    score += 40.0
                else:
                    # Penalize unnecessary upgrades, especially if larger rooms are needed soon
                    score -= 22.0 * rank_diff
                    if room.room_type == "family" and upcoming_family > 0:
                        score -= 30.0
                    if room.room_type == "double" and upcoming_double > 0:
                        score -= 15.0

                # Protect floor 1 rooms for step_free guests
                if not step_free and room.floor == 1:
                    score -= 30.0
                    if upcoming_step_free > 0:
                        score -= 35.0

                if allow_minor_repair and room.repair_needed:
                    score -= 80.0

                # Avoid rooms that have a future inspection notice even if outside stay_until
                if has_future_restriction is not None and has_future_restriction(room.room):
                    score -= 25.0

                # Apply guest comment preferences (floor bounds & soft preferences)
                min_floor = prefs.get("min_floor")
                max_floor = prefs.get("max_floor")
                if min_floor is not None and not step_free:
                    score += 60.0 if room.floor >= int(min_floor) else -90.0
                elif prefs.get("high_floor") and not step_free:
                    score += 25.0 if room.floor >= 3 else -15.0

                if max_floor is not None and not step_free:
                    score += 60.0 if room.floor <= int(max_floor) else -90.0
                    # Prefer floor 2 over floor 1 when max_floor >= 2 so floor 1 stays free for step_free
                    if room.floor == int(max_floor) and int(max_floor) >= 2:
                        score += 10.0

                if prefs.get("quiet"):
                    score += room.floor * 4.0
                    if room.room % 10 in (2, 4, 5):
                        score += 2.0
                if prefs.get("low_floor") and not step_free:
                    score += max(0, 5 - room.floor) * 3.0
                if prefs.get("needs_crib") and room.type_rank >= 2:
                    score += 6.0

                # Deterministic tie-breaker: prefer higher floors for non-step-free, lower room number
                floor_tie = room.floor if not step_free else -room.floor
                candidates.append((score, floor_tie * 100 - room.room, room))

            if candidates:
                break

        if not candidates:
            return None

        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return candidates[0][2]
