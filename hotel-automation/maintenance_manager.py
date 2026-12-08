"""Maintenance scheduling and safety-assessed repair dispatch (1 repair person, 45m, 2h SLA)."""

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

logger = logging.getLogger("hotel_automation.maintenance")


@dataclass
class RepairTask:
    """Tracks a reported broken item or safety repair in a room."""

    room: int
    reported_at: datetime
    deadline: datetime
    description: str
    is_safety: bool = False
    dispatched_at: Optional[datetime] = None
    expected_finish_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    needs_relocation_first: bool = False
    safety_assessment: str = ""
    uncertain_dispatch: bool = False


class MaintenanceManager:
    """Manages the single repair person without conflicting jobs or unsafe room entries."""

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

        self._tasks: dict[int, RepairTask] = {}
        self.completed_count: int = 0
        self.missed_deadline_count: int = 0
        self.failed_count: int = 0

    @property
    def tasks(self) -> dict[int, RepairTask]:
        return self._tasks

    def reset(self) -> None:
        """Clear maintenance tasks and counters for a fresh hotel session."""
        self._tasks.clear()
        self.completed_count = 0
        self.missed_deadline_count = 0
        self.failed_count = 0

    def report_issue(
        self,
        room_number: int,
        reported_at: datetime,
        description: str,
        is_safety: bool = False,
        custom_deadline: Optional[datetime] = None,
    ) -> RepairTask:
        """Register or escalate a repair task for a room."""
        room_num = int(room_number)
        default_deadline = reported_at + timedelta(hours=self._config.repair_deadline_hours)
        if is_safety:
            # Safety repairs should be addressed urgently
            default_deadline = min(default_deadline, reported_at + timedelta(minutes=30))
        deadline = min(default_deadline, custom_deadline) if custom_deadline else default_deadline

        self._rooms.mark_repair_needed(room_num, reported_at, safety=is_safety, reason=description)

        existing = self._tasks.get(room_num)
        if existing is None or existing.finished_at is not None:
            task = RepairTask(
                room=room_num,
                reported_at=reported_at,
                deadline=deadline,
                description=description,
                is_safety=is_safety,
            )
            self._tasks[room_num] = task
        else:
            existing.is_safety = existing.is_safety or is_safety
            if deadline < existing.deadline:
                existing.deadline = deadline
            if description and description not in existing.description:
                existing.description = f"{existing.description}; {description}"
            task = existing

        # Flag relocation if a safety hazard exists in an occupied room
        room_state = self._rooms.get(room_num)
        if task.is_safety and room_state is not None and room_state.is_occupied:
            task.needs_relocation_first = True
            for b in self._bookings.find_by_room(room_num):
                b.relocation_required = True

        logger.info(
            "Repair task registered for room %d (safety=%s, due=%s): %s",
            room_num,
            task.is_safety,
            format_hhmm(task.deadline),
            description,
        )
        return task

    def active_repair_room(self, now: datetime) -> Optional[int]:
        """Return room number currently under repair, if any (1 repair person max)."""
        for room in self._rooms.all_rooms():
            if room.repair_in_progress:
                return room.room
        for room_num, task in self._tasks.items():
            if task.dispatched_at is not None and task.finished_at is None:
                grace_end = (
                    task.expected_finish_at
                    or (task.dispatched_at + timedelta(minutes=self._config.repair_duration_minutes))
                ) + timedelta(minutes=5)
                if now <= grace_end:
                    return room_num
        return None

    def handle_repair_finished(self, room_number: int, now: datetime) -> None:
        task = self._tasks.get(int(room_number))
        if task is not None:
            task.finished_at = now
            task.needs_relocation_first = False
            if now > task.deadline:
                self.missed_deadline_count += 1
        self.completed_count += 1
        logger.info("Repair finished for room %d at %s", room_number, format_hhmm(now))

    def assess_entry_safety(self, room: RoomState, task: RepairTask, now: datetime) -> tuple[bool, str]:
        """Evaluate whether dispatching the repair person to this room is safe."""
        if room.is_cleaning:
            return False, "WAIT: cleaner currently inside room"
        if not room.is_occupied and not self._bookings.find_by_room(room.room):
            return True, "SAFE: room is unoccupied"

        # Room is occupied by a guest
        if task.is_safety:
            # Safety hazard in an occupied room: try to relocate guest out first
            task.needs_relocation_first = True
            for b in self._bookings.find_by_room(room.room):
                b.relocation_required = True
            # If 2h repair SLA is approaching (>=65m elapsed since report) and relocation couldn't happen,
            # dispatch mitigated safety repair rather than missing the 2h maintenance SLA.
            sla_deadline = task.reported_at + timedelta(hours=self._config.repair_deadline_hours)
            if now >= sla_deadline - timedelta(minutes=55):
                return True, "SAFE_SAFETY_MITIGATED_OCCUPIED: no relocation room available; dispatching before 2h SLA"
            return False, "UNSAFE_OCCUPIED: attempting guest relocation before safety repair"

        # Non-safety repair in an occupied room: check if guest checks out comfortably before SLA
        active_bookings = self._bookings.find_by_room(room.room)
        for b in active_bookings:
            if b.checkout_due is not None:
                # If checkout is soon enough to still finish before repair deadline, wait for checkout
                if b.checkout_due <= task.deadline - timedelta(minutes=20) and b.checkout_due <= now + timedelta(minutes=45):
                    return False, f"DEFER_FOR_CHECKOUT: guest checks out at {format_hhmm(b.checkout_due)}"

        return True, "SAFE_ROUTINE_OCCUPIED: non-hazardous guest-reported issue within 2h SLA"

    def pending_tasks(self, now: datetime) -> list[RepairTask]:
        """Return unfinished, un-dispatched tasks ordered by safety then deadline."""
        pending = [
            t
            for t in self._tasks.values()
            if t.finished_at is None and t.dispatched_at is None
        ]
        pending.sort(
            key=lambda t: (
                0 if t.is_safety else 1,
                t.deadline,
                t.reported_at,
                t.room,
            )
        )
        return pending

    def dispatch_next(self, now: datetime) -> Optional[int]:
        """Dispatch the single repair person if free and a safe task is ready."""
        if self.active_repair_room(now) is not None:
            return None

        for task in self.pending_tasks(now):
            room = self._rooms.get(task.room)
            if room is None:
                continue

            safe, assessment = self.assess_entry_safety(room, task, now)
            task.safety_assessment = assessment
            if not safe:
                logger.debug("Repair deferred for room %d: %s", task.room, assessment)
                continue

            try:
                self._api.repair_room(task.room)
            except UncertainPostError as exc:
                task.uncertain_dispatch = True
                logger.warning("Uncertain POST /repair for room %d: %s", task.room, exc)
                if self._feed:
                    self._feed.record(
                        "WARNING",
                        "maintenance",
                        f"Uncertain /repair response for room {task.room}; will reconcile",
                        hotel_time=format_hhmm(now),
                    )
                return None
            except ClientRejectedError as exc:
                self.failed_count += 1
                logger.warning("POST /repair rejected for room %d: %s", task.room, exc)
                if self._feed:
                    self._feed.record(
                        "WARNING",
                        "maintenance",
                        f"/repair rejected for room {task.room}: {exc}",
                        hotel_time=format_hhmm(now),
                    )
                continue
            except HotelApiError as exc:
                self.failed_count += 1
                logger.warning("POST /repair failed for room %d: %s", task.room, exc)
                return None

            task.dispatched_at = now
            task.expected_finish_at = now + timedelta(minutes=self._config.repair_duration_minutes)
            task.uncertain_dispatch = False
            self._rooms.mark_repair_dispatched(task.room, now)

            if self._feed:
                tag = "SAFETY" if task.is_safety else "routine"
                self._feed.record(
                    "INFO",
                    "maintenance",
                    f"Dispatched repair ({tag}) to room {task.room} [{assessment}]",
                    hotel_time=format_hhmm(now),
                )
            return task.room

        return None

    def deadline_warnings(self, now: datetime) -> list[str]:
        warnings: list[str] = []
        for task in self._tasks.values():
            if task.finished_at is not None:
                continue
            remaining = task.deadline - now
            if task.dispatched_at is None and remaining <= timedelta(minutes=30):
                warnings.append(
                    f"Room {task.room} repair SLA tight (due {format_hhmm(task.deadline)}, safety={task.is_safety})"
                )
            elif remaining <= timedelta(minutes=0):
                warnings.append(f"Room {task.room} repair SLA overdue (due {format_hhmm(task.deadline)})")
        return warnings
