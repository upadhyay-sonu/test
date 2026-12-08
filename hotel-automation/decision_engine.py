"""Central intelligent decision engine, urgency scoring, and assessment tracker."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import Any, Optional

from api_client import ClientRejectedError, HotelApiClient, HotelApiError, UncertainPostError
from booking_manager import BookingManager, BookingState
from cleaning_manager import CleaningManager
from config import HotelConfig
from logger import ActivityFeed
from maintenance_manager import MaintenanceManager
from message_manager import MessageManager
from notice_manager import NoticeManager
from room_manager import RoomManager
from time_utils import format_hhmm, format_hotel_time

logger = logging.getLogger("hotel_automation.decision")


@dataclass
class DecisionCycleResult:
    """Summary of actions executed during one decision cycle."""

    reconcile_needed: bool = False
    safety_replies_sent: int = 0
    routine_replies_sent: int = 0
    rooms_assigned: int = 0
    notice_actions: int = 0
    repairs_dispatched: int = 0
    cleanings_dispatched: int = 0
    warnings: list[str] = field(default_factory=list)


class DecisionEngine:
    """Evaluates hotel state, resolves operational conflicts, and maximizes assessment score."""

    def __init__(
        self,
        config: HotelConfig,
        api_client: HotelApiClient,
        room_manager: RoomManager,
        booking_manager: BookingManager,
        cleaning_manager: CleaningManager,
        maintenance_manager: MaintenanceManager,
        message_manager: MessageManager,
        notice_manager: NoticeManager,
        activity_feed: Optional[ActivityFeed] = None,
    ) -> None:
        self._config = config
        self._api = api_client
        self._rooms = room_manager
        self._bookings = booking_manager
        self._cleaning = cleaning_manager
        self._maintenance = maintenance_manager
        self._messages = message_manager
        self._notices = notice_manager
        self._feed = activity_feed

        # Performance & compliance metrics
        self.assignments_completed: int = 0
        self.assignments_failed: int = 0
        self.rule_violations_prevented: int = 0
        self.comment_honored_count: int = 0
        self.comment_total_count: int = 0
        self.uncertain_post_events: int = 0
        self._last_no_room_log_at: dict[str, datetime] = {}

    def reset(self) -> None:
        """Clear decision-engine metrics for a fresh hotel session."""
        self.assignments_completed = 0
        self.assignments_failed = 0
        self.rule_violations_prevented = 0
        self.comment_honored_count = 0
        self.comment_total_count = 0
        self.uncertain_post_events = 0
        self._last_no_room_log_at.clear()

    def _check_existing_assignments_validity(self, now: datetime) -> None:
        """Detect if any currently assigned booking has an invalid or restricted room."""
        for booking in self._bookings.active_bookings():
            if booking.room is None or booking.relocation_required:
                continue
            room_state = self._rooms.get(booking.room)
            if room_state is None:
                continue

            # Check room type / step_free constraint violation (e.g. from booking.changed)
            req_rank = {"single": 1, "double": 2, "family": 3}.get(booking.required_room_type, 1)
            if room_state.type_rank < req_rank:
                booking.relocation_required = True
            if booking.effective_step_free and room_state.floor != 1:
                booking.relocation_required = True
            if room_state.repair_safety:
                booking.relocation_required = True

    def _assign_pending_bookings(self, now: datetime, result: DecisionCycleResult) -> None:
        """Assign suitable clean, free rooms to arriving/waiting/relocating guests."""
        pending = self._bookings.bookings_needing_room(
            now=now,
            lookahead_minutes=self._config.assign_lookahead_minutes,
        )
        if not pending:
            return

        restricted_set = set(self._notices.restricted_rooms_map(now).keys())
        all_active = self._bookings.active_bookings()

        for booking in pending:
            # Skip rapid retries if we just attempted assignment very recently without new info
            if (
                booking.last_assign_attempt_at is not None
                and (now - booking.last_assign_attempt_at) < timedelta(seconds=15)
                and not booking.arrived
            ):
                continue

            occupied_booking_rooms = self._bookings.occupied_room_numbers()
            if booking.room is not None:
                occupied_booking_rooms.discard(booking.room)

            candidate = self._rooms.find_best_room(
                required_type=booking.required_room_type,
                step_free=booking.effective_step_free,
                booking_id=booking.booking_id,
                preferences=booking.preferences,
                upcoming_bookings=all_active,
                is_room_restricted=lambda r, until: self._notices.is_room_restricted(r, until, now=now),
                has_future_restriction=lambda r: self._notices.has_future_restriction(r, now),
                stay_until=booking.estimated_checkout(now),
                exclude_rooms=restricted_set,
                occupied_booking_rooms=occupied_booking_rooms,
            )
            if candidate is None:
                msg = (
                    f"No clean free suitable room for {booking.guest} ({booking.booking_id}, "
                    f"type={booking.required_room_type}, step_free={booking.effective_step_free})"
                )
                result.warnings.append(msg)
                last_log = self._last_no_room_log_at.get(booking.booking_id)
                if last_log is None or (now - last_log) >= timedelta(minutes=5):
                    logger.warning(msg)
                    self._last_no_room_log_at[booking.booking_id] = now
                continue

            # Final hard-rule verification before calling POST /assign
            ok, reason = self._rooms.is_room_eligible(
                room=candidate,
                required_type=booking.required_room_type,
                step_free=booking.effective_step_free,
                booking_id=booking.booking_id,
                is_room_restricted=lambda r, until: self._notices.is_room_restricted(r, until, now=now),
                stay_until=booking.estimated_checkout(now),
                allow_minor_repair_needed=True,
            )
            if not ok:
                self.rule_violations_prevented += 1
                logger.warning("Prevented invalid room assignment %d (%s)", candidate.room, reason)
                continue

            old_room = booking.room
            booking.last_assign_attempt_at = now

            try:
                self._api.assign_room(booking.booking_id, candidate.room)
            except UncertainPostError as exc:
                self.uncertain_post_events += 1
                result.reconcile_needed = True
                logger.warning("Uncertain POST /assign for %s -> %d: %s", booking.booking_id, candidate.room, exc)
                if self._feed:
                    self._feed.record(
                        "WARNING",
                        "assign",
                        f"Uncertain /assign for {booking.booking_id} -> {candidate.room}; reconciling state",
                        hotel_time=format_hhmm(now),
                    )
                break
            except ClientRejectedError as exc:
                err_text = str(exc).lower()
                if any(w in err_text for w in ("not arrived", "before arrival", "early", "cannot assign yet")):
                    booking.preassign_blocked_until_arrival = True
                    logger.info("Booking %s deferred until guest.arrived (%s)", booking.booking_id, exc)
                else:
                    self.assignments_failed += 1
                    result.reconcile_needed = True
                    logger.warning("POST /assign rejected for %s -> %d: %s", booking.booking_id, candidate.room, exc)
                    if self._feed:
                        self._feed.record(
                            "WARNING",
                            "assign",
                            f"/assign rejected for {booking.booking_id} -> {candidate.room}: {exc}",
                            hotel_time=format_hhmm(now),
                        )
                continue
            except HotelApiError as exc:
                self.assignments_failed += 1
                logger.warning("POST /assign error for %s -> %d: %s", booking.booking_id, candidate.room, exc)
                continue

            # Update local state safely
            if old_room is not None and old_room != candidate.room:
                old_state = self._rooms.get(old_room)
                if old_state is not None:
                    if old_state.is_occupied:
                        old_state.occupied_by = None
                        old_state.clean = False
                        old_state.dirty_since = old_state.dirty_since or now
                    else:
                        self._rooms.release_reservation(old_room, booking.booking_id)

            if booking.arrived:
                self._rooms.mark_occupied(candidate.room, booking.guest, booking.booking_id)
            else:
                self._rooms.mark_reserved(candidate.room, booking.booking_id, now)

            self._bookings.mark_assigned(booking.booking_id, candidate.room, now)
            self.assignments_completed += 1
            result.rooms_assigned += 1

            # Track guest comment honoring
            if booking.comment:
                self.comment_total_count += 1
                honored = True
                if booking.effective_step_free and candidate.floor != 1:
                    honored = False
                if honored:
                    self.comment_honored_count += 1

            if self._feed:
                action_word = f"Relocated {old_room} ->" if old_room else "Assigned"
                self._feed.record(
                    "INFO",
                    "assign",
                    f"{action_word} Room {candidate.room} ({candidate.room_type}, F{candidate.floor}) to {booking.guest} [{booking.booking_id}]",
                    hotel_time=format_hhmm(now),
                )

    def _send_safety_messages_first(self, now: datetime) -> int:
        """Prioritize immediate replies to safety messages (30m SLA)."""
        sent = 0
        for msg in self._messages.pending_messages():
            if not msg.is_safety:
                continue
            if msg.replied or msg.uncertain_reply:
                continue
            sent_ids = self._messages.send_pending_replies(now, max_replies=1)
            if not sent_ids:
                break
            sent += len(sent_ids)
        return sent

    def evaluate_and_act(self, now: datetime) -> DecisionCycleResult:
        """Execute one complete priority-ordered decision cycle."""
        result = DecisionCycleResult()

        # 1. Immediate safety risks: safety messages first
        result.safety_replies_sent = self._send_safety_messages_first(now)

        # 2. Check existing assignments & process operational notices (relocations + restrictions)
        self._check_existing_assignments_validity(now)
        notice_actions = self._notices.process_notices(now)
        result.notice_actions = len(notice_actions)

        # 3. Assign arriving guests & any pending safety/booking relocations
        self._assign_pending_bookings(now, result)

        # 4. Sync cleaning tasks with active notice deadlines & dispatch repair/housekeeping
        notice_deadlines = self._notices.restricted_rooms_map(now)
        self._cleaning.sync_tasks(now, notice_deadlines=notice_deadlines)

        # Evaluate dynamic conflict between repair and cleaning:
        # Safety repairs & tight notice deadlines run before routine work.
        repaired_room = self._maintenance.dispatch_next(now)
        if repaired_room is not None:
            result.repairs_dispatched = 1

        cleaned_rooms = self._cleaning.dispatch_next(
            now=now,
            notice_rooms=set(notice_deadlines.keys()),
        )
        result.cleanings_dispatched = len(cleaned_rooms)

        # 5. Send routine guest message replies (2h SLA)
        routine_ids = self._messages.send_pending_replies(now)
        result.routine_replies_sent = len(routine_ids)

        # Aggregate live deadline warnings
        result.warnings.extend(self._notices.deadline_warnings(now))
        result.warnings.extend(self._maintenance.deadline_warnings(now))
        result.warnings.extend(self._cleaning.deadline_warnings(now))
        result.warnings.extend(self._messages.deadline_warnings(now))

        # Request immediate reconciliation if any cleaning/repair just finished or uncertain POST occurred
        if any(t.needs_verification for t in self._cleaning.tasks.values()):
            result.reconcile_needed = True

        return result

    def generate_performance_report(self, now: datetime) -> dict[str, Any]:
        """Compute estimated score breakdown and operational metrics across all 5 categories."""
        # 1. Room allocation (30 pts)
        active = self._bookings.active_bookings()
        overdue_unassigned = [
            b for b in active
            if b.room is None and (b.arrived or (b.arrival_time is not None and b.arrival_time <= now))
        ]
        alloc_ratio = 1.0
        total_assign_attempts = self.assignments_completed + len(overdue_unassigned)
        if total_assign_attempts > 0:
            alloc_ratio = self.assignments_completed / total_assign_attempts
        room_alloc_score = round(30.0 * alloc_ratio, 1)

        # 2. Guest comments (15 pts)
        if self.comment_total_count > 0:
            comment_score = round(15.0 * (self.comment_honored_count / self.comment_total_count), 1)
        else:
            comment_score = 15.0

        # 3. Cleaning (10 pts)
        if self._cleaning.completed_count > 0:
            on_time_clean = max(0, self._cleaning.completed_count - self._cleaning.missed_deadline_count)
            clean_score = round(10.0 * (on_time_clean / self._cleaning.completed_count), 1)
        else:
            clean_score = 10.0

        # 4. Messages and repairs (20 pts)
        msg_overdue = sum(1 for m in self._messages.pending_messages() if now > m.deadline)
        msg_denom = self._messages.replied_count + msg_overdue
        msg_on_time = max(0, self._messages.replied_count - self._messages.missed_deadline_count)
        rep_overdue = sum(1 for t in self._maintenance.pending_tasks(now) if now > t.deadline)
        rep_denom = self._maintenance.completed_count + rep_overdue
        rep_on_time = max(0, self._maintenance.completed_count - self._maintenance.missed_deadline_count)
        mr_denom = msg_denom + rep_denom
        if mr_denom > 0:
            mr_score = round(20.0 * ((msg_on_time + rep_on_time) / mr_denom), 1)
        else:
            mr_score = 20.0

        # 5. Operational notice (25 pts)
        notice_total = len(self._notices.notices)
        if notice_total > 0:
            notice_score = round(25.0 * (self._notices.notices_verified_on_time / notice_total), 1)
        else:
            notice_score = 25.0

        total_estimated = round(room_alloc_score + comment_score + clean_score + mr_score + notice_score, 1)

        improvements: list[str] = []
        if overdue_unassigned:
            improvements.append(f"{len(overdue_unassigned)} arrived/due guest(s) waiting for a suitable clean room.")
        if self._cleaning.missed_deadline_count > 0:
            improvements.append(f"{self._cleaning.missed_deadline_count} cleaning job(s) missed the 4-hour SLA.")
        if self._messages.missed_deadline_count > 0:
            improvements.append(f"{self._messages.missed_deadline_count} message reply(ies) missed SLA.")
        if self._maintenance.missed_deadline_count > 0:
            improvements.append(f"{self._maintenance.missed_deadline_count} repair job(s) missed the 2-hour SLA.")
        if self._notices.notices_missed > 0:
            improvements.append(f"{self._notices.notices_missed} operational notice(s) missed preparation deadline.")
        if not improvements:
            improvements.append("All active SLAs and operational constraints are currently on track.")

        return {
            "hotel_time": format_hotel_time(now),
            "estimated_total_score": total_estimated,
            "categories": {
                "room_allocation_30": {
                    "estimated_score": room_alloc_score,
                    "completed": self.assignments_completed,
                    "failed": self.assignments_failed,
                    "overdue_unassigned": len(overdue_unassigned),
                    "violations_prevented": self.rule_violations_prevented,
                },
                "guest_comments_15": {
                    "estimated_score": comment_score,
                    "honored": self.comment_honored_count,
                    "total_with_comments": self.comment_total_count,
                },
                "cleaning_10": {
                    "estimated_score": clean_score,
                    "completed": self._cleaning.completed_count,
                    "missed_deadlines": self._cleaning.missed_deadline_count,
                    "failed": self._cleaning.failed_count,
                },
                "messages_and_repairs_20": {
                    "estimated_score": mr_score,
                    "messages_replied": self._messages.replied_count,
                    "messages_missed_sla": self._messages.missed_deadline_count,
                    "repairs_completed": self._maintenance.completed_count,
                    "repairs_missed_sla": self._maintenance.missed_deadline_count,
                },
                "operational_notice_25": {
                    "estimated_score": notice_score,
                    "total_notices": notice_total,
                    "verified_on_time": self._notices.notices_verified_on_time,
                    "missed": self._notices.notices_missed,
                    "relocations": self._notices.relocations_completed,
                    "escalations": self._notices.escalations_triggered,
                },
            },
            "areas_for_improvement": improvements,
        }

    def format_performance_report(self, now: datetime) -> str:
        report = self.generate_performance_report(now)
        cats = report["categories"]
        lines = [
            "=== AZZURRO HOTELS PERFORMANCE REPORT ===",
            f"Hotel Time: {report['hotel_time']}",
            f"Estimated Score (local SLA tracker): {report['estimated_total_score']} / 100.0",
            f"  1. Room allocation (30):     {cats['room_allocation_30']['estimated_score']} pts "
            f"(assigned={cats['room_allocation_30']['completed']}, overdue={cats['room_allocation_30']['overdue_unassigned']})",
            f"  2. Guest comments (15):      {cats['guest_comments_15']['estimated_score']} pts "
            f"({cats['guest_comments_15']['honored']}/{cats['guest_comments_15']['total_with_comments']})",
            f"  3. Cleaning (10):            {cats['cleaning_10']['estimated_score']} pts "
            f"(done={cats['cleaning_10']['completed']}, missed={cats['cleaning_10']['missed_deadlines']})",
            f"  4. Messages & repairs (20):  {cats['messages_and_repairs_20']['estimated_score']} pts "
            f"(replies={cats['messages_and_repairs_20']['messages_replied']}, repairs={cats['messages_and_repairs_20']['repairs_completed']})",
            f"  5. Operational notice (25):  {cats['operational_notice_25']['estimated_score']} pts "
            f"(on_time={cats['operational_notice_25']['verified_on_time']}/{cats['operational_notice_25']['total_notices']}, "
            f"relocations={cats['operational_notice_25']['relocations']})",
            "Notes:",
        ]
        for item in report["areas_for_improvement"]:
            lines.append(f"  - {item}")
        return "\n".join(lines)
