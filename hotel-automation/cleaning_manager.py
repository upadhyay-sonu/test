"""Housekeeping scheduling and tracking (2 cleaners, 30m job, 4h SLA)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Optional

from api_client import ClientRejectedError, HotelApiClient, HotelApiError, UncertainPostError
from booking_manager import BookingManager
from config import HotelConfig
from logger import ActivityFeed
from room_manager import RoomManager, RoomState
from time_utils import format_hhmm

logger = logging.getLogger("hotel_automation.cleaning")


@dataclass
class CleaningTask:
    """Tracks a dirty room requiring cleaning."""

    room: int
    dirty_since: datetime
    deadline: datetime
    dispatched_at: Optional[datetime] = None
    expected_finish_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    needs_verification: bool = False
    priority_reason: str = "routine"
    uncertain_dispatch: bool = False


class CleaningManager:
    """Manages the 2-cleaner housekeeping queue without overlaps or occupied-room entry."""

    def __init__(
        self,
        config: HotelConfig,
        api_client: HotelApiClient,
        room_manager: RoomManager,
        booking_manager: BookingManager,
        activity_feed: Optional[ActivityFeed] = None,
    ) -> None:
        self._config = config
        self._api = api_client
        self._rooms = room_manager
        self._bookings = booking_manager
        self._feed = activity_feed

        self._tasks: dict[int, CleaningTask] = {}
        self.completed_count: int = 0
        self.missed_deadline_count: int = 0
        self.failed_count: int = 0

    @property
    def tasks(self) -> dict[int, CleaningTask]:
        return self._tasks

    def reset(self) -> None:
        """Clear cleaning tasks and counters for a fresh hotel session."""
        self._tasks.clear()
        self.completed_count = 0
        self.missed_deadline_count = 0
        self.failed_count = 0

    def active_cleaners_count(self, now: datetime) -> int:
        """Count rooms currently being cleaned (API flag or active local dispatch)."""
        active_rooms: set[int] = set()
        for room in self._rooms.all_rooms():
            if room.cleaner_inside:
                active_rooms.add(room.room)
        for room_num, task in self._tasks.items():
            if task.dispatched_at is not None and task.finished_at is None:
                # Consider active until expected_finish + 5m grace or cleaning.finished event
                grace_end = (task.expected_finish_at or (task.dispatched_at + timedelta(minutes=self._config.cleaning_duration_minutes))) + timedelta(minutes=5)
                if now <= grace_end:
                    active_rooms.add(room_num)
        return len(active_rooms)

    def sync_tasks(
        self,
        now: datetime,
        notice_deadlines: Optional[dict[int, datetime]] = None,
    ) -> None:
        """Ensure every dirty room has a tracked CleaningTask with accurate deadline."""
        notice_map = notice_deadlines or {}
        for room in self._rooms.all_rooms():
            if room.clean and not room.is_cleaning:
                existing = self._tasks.get(room.room)
                if existing is not None and existing.finished_at is None:
                    existing.finished_at = now
                    existing.needs_verification = False
                continue

            if not room.clean:
                dirty_since = room.dirty_since or now
                base_deadline = dirty_since + timedelta(hours=self._config.cleaning_deadline_hours)
                notice_dl = notice_map.get(room.room)
                effective_dl = min(base_deadline, notice_dl) if notice_dl else base_deadline
                reason = "notice_deadline" if notice_dl and notice_dl <= base_deadline else "checkout_sla"

                task = self._tasks.get(room.room)
                if task is None or task.finished_at is not None:
                    self._tasks[room.room] = CleaningTask(
                        room=room.room,
                        dirty_since=dirty_since,
                        deadline=effective_dl,
                        dispatched_at=room.cleaning_dispatched_at,
                        expected_finish_at=(
                            room.cleaning_dispatched_at + timedelta(minutes=self._config.cleaning_duration_minutes)
                            if room.cleaning_dispatched_at
                            else None
                        ),
                        priority_reason=reason,
                    )
                else:
                    if effective_dl < task.deadline:
                        task.deadline = effective_dl
                        task.priority_reason = reason
                    if task.uncertain_dispatch and room.cleaner_inside:
                        task.uncertain_dispatch = False
                        task.dispatched_at = task.dispatched_at or now
                        task.expected_finish_at = task.dispatched_at + timedelta(
                            minutes=self._config.cleaning_duration_minutes
                        )

    def handle_cleaning_finished(self, room_number: int, now: datetime) -> None:
        """Mark cleaning complete and flag for immediate GET /rooms verification."""
        task = self._tasks.get(int(room_number))
        if task is not None:
            task.finished_at = now
            task.needs_verification = True
            if now > task.deadline:
                self.missed_deadline_count += 1
        self.completed_count += 1
        logger.info("Cleaning finished for room %s at %s", room_number, format_hhmm(now))

    def _is_room_safe_to_clean(self, room: RoomState) -> tuple[bool, str]:
        if room.is_occupied:
            return False, f"occupied by {room.occupied_by}"
        active_bookings = self._bookings.find_by_room(room.room)
        for b in active_bookings:
            if b.arrived or b.is_checked_in:
                return False, f"active guest booking {b.booking_id}"
        if room.is_cleaning:
            return False, "already being cleaned"
        if room.repair_in_progress:
            return False, "repair currently in progress"
        return True, "ok"

    def _score_task_urgency(
        self,
        task: CleaningTask,
        room: RoomState,
        now: datetime,
        notice_rooms: set[int],
    ) -> tuple[int, float, datetime]:
        """Lower tuple = higher priority."""
        # Demand check: do upcoming unassigned arrivals need this room's type or floor 1?
        relocating = [b for b in self._bookings.active_bookings() if b.relocation_required]
        needed_for_relocation = any(
            b.required_room_type == room.room_type
            and (not b.effective_step_free or room.floor == 1)
            for b in relocating
        )

        unassigned = [
            b
            for b in self._bookings.active_bookings()
            if b.room is None or b.relocation_required
        ]
        needs_floor1 = room.floor == 1 and any(b.effective_step_free for b in unassigned)
        needs_type = any(b.required_room_type == room.room_type for b in unassigned)
        imminent_arrival = any(
            (b.arrived or (b.arrival_time is not None and b.arrival_time <= now + timedelta(minutes=45)))
            and (not b.effective_step_free or room.floor == 1)
            for b in unassigned
        )

        if room.room in notice_rooms or needed_for_relocation:
            tier = 0
        elif needs_floor1 or (needs_type and imminent_arrival):
            tier = 1
        elif imminent_arrival:
            tier = 2
        else:
            tier = 3

        slack_minutes = (task.deadline - now).total_seconds() / 60.0
        return (tier, slack_minutes, task.dirty_since)

    def pending_tasks(self, now: datetime, notice_rooms: Optional[set[int]] = None) -> list[CleaningTask]:
        """Return cleanable pending tasks sorted by operational urgency."""
        notice_set = notice_rooms or set()
        pending: list[tuple[tuple[int, float, datetime], CleaningTask]] = []
        for room_num, task in self._tasks.items():
            if task.finished_at is not None or task.dispatched_at is not None:
                continue
            room = self._rooms.get(room_num)
            if room is None or room.clean:
                continue
            safe, _ = self._is_room_safe_to_clean(room)
            if not safe:
                continue
            pending.append((self._score_task_urgency(task, room, now, notice_set), task))

        pending.sort(key=lambda item: item[0])
        return [item[1] for item in pending]

    def dispatch_next(
        self,
        now: datetime,
        notice_rooms: Optional[set[int]] = None,
        max_dispatches: Optional[int] = None,
    ) -> list[int]:
        """Dispatch cleaners up to capacity (2) for highest-priority dirty rooms."""
        dispatched_rooms: list[int] = []
        active = self.active_cleaners_count(now)
        available_slots = max(0, self._config.cleaner_count - active)
        if max_dispatches is not None:
            available_slots = min(available_slots, max_dispatches)

        if available_slots <= 0:
            return dispatched_rooms

        for task in self.pending_tasks(now, notice_rooms=notice_rooms):
            if available_slots <= 0:
                break
            room = self._rooms.get(task.room)
            if room is None:
                continue
            safe, reason = self._is_room_safe_to_clean(room)
            if not safe:
                logger.debug("Skipping clean for room %d: %s", task.room, reason)
                continue

            try:
                self._api.clean_room(task.room)
            except UncertainPostError as exc:
                task.uncertain_dispatch = True
                logger.warning("Uncertain POST /clean for room %d: %s", task.room, exc)
                if self._feed:
                    self._feed.record(
                        "WARNING",
                        "cleaning",
                        f"Uncertain /clean response for room {task.room}; will reconcile",
                        hotel_time=format_hhmm(now),
                    )
                break
            except ClientRejectedError as exc:
                self.failed_count += 1
                logger.warning("POST /clean rejected for room %d: %s", task.room, exc)
                if "occupied" in str(exc).lower():
                    # Reconcile via next GET /rooms instead of retrying blindly
                    task.dispatched_at = None
                elif "already" in str(exc).lower() or "cleaning" in str(exc).lower():
                    task.dispatched_at = now
                    task.expected_finish_at = now + timedelta(minutes=self._config.cleaning_duration_minutes)
                    self._rooms.mark_cleaning_dispatched(task.room, now)
                if self._feed:
                    self._feed.record(
                        "WARNING",
                        "cleaning",
                        f"/clean rejected for room {task.room}: {exc}",
                        hotel_time=format_hhmm(now),
                    )
                continue
            except HotelApiError as exc:
                self.failed_count += 1
                logger.warning("POST /clean failed for room %d: %s", task.room, exc)
                continue

            task.dispatched_at = now
            task.expected_finish_at = now + timedelta(minutes=self._config.cleaning_duration_minutes)
            task.uncertain_dispatch = False
            self._rooms.mark_cleaning_dispatched(task.room, now)
            dispatched_rooms.append(task.room)
            available_slots -= 1

            if self._feed:
                self._feed.record(
                    "INFO",
                    "cleaning",
                    f"Dispatched cleaner to room {task.room} (due {format_hhmm(task.deadline)}, {task.priority_reason})",
                    hotel_time=format_hhmm(now),
                )

        return dispatched_rooms

    def deadline_warnings(self, now: datetime) -> list[str]:
        """Return warnings for dirty rooms at risk of missing the 4h cleaning SLA."""
        warnings: list[str] = []
        job_duration = timedelta(minutes=self._config.cleaning_duration_minutes)
        for task in self._tasks.values():
            if task.finished_at is not None:
                continue
            remaining = task.deadline - now
            if task.dispatched_at is None and remaining <= job_duration + timedelta(minutes=20):
                warnings.append(
                    f"Room {task.room} cleaning SLA tight (due {format_hhmm(task.deadline)}, 30m job)"
                )
            elif remaining <= timedelta(minutes=0):
                warnings.append(f"Room {task.room} cleaning SLA overdue (due {format_hhmm(task.deadline)})")
        return warnings
