"""Main event-driven scheduler, reconciliation loop, and live terminal monitor."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import signal
import time
from typing import Any, Optional

from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from api_client import AuthenticationError, ClientRejectedError, HotelApiClient, HotelApiError, SessionFinishedError
from booking_manager import BookingManager
from cleaning_manager import CleaningManager
from config import HotelConfig
from decision_engine import DecisionCycleResult, DecisionEngine
from event_manager import EventManager
from llm_helper import OptionalLLMClient
from logger import ActivityFeed
from maintenance_manager import MaintenanceManager
from message_manager import MessageManager
from notice_manager import NoticeManager
from room_manager import RoomManager
from time_utils import HotelClock, format_hhmm, format_hotel_time, parse_hotel_time

logger = logging.getLogger("hotel_automation.scheduler")


def is_hotel_day_finished(status_payload: dict[str, Any]) -> bool:
    """Safely detect whether GET /status indicates the hotel day has ended."""
    if not isinstance(status_payload, dict):
        return False
    for key in ("day_finished", "finished", "completed", "ended", "is_finished", "done"):
        if status_payload.get(key) is True:
            return True
    if status_payload.get("active") is False or status_payload.get("running") is False:
        return True
    status_str = str(status_payload.get("status") or status_payload.get("state") or "").strip().lower()
    if status_str in ("finished", "completed", "ended", "closed", "done"):
        return True
    return False


class HotelScheduler:
    """Orchestrates event polling, periodic reconciliation, decision cycles, and UI."""

    def __init__(
        self,
        config: HotelConfig,
        api_client: Optional[HotelApiClient] = None,
        clock: Optional[HotelClock] = None,
    ) -> None:
        self.config = config
        self.clock = clock or HotelClock()
        self.api = api_client or HotelApiClient(config=config, clock=self.clock)
        self.feed = ActivityFeed(config.log_dir)
        self.llm = OptionalLLMClient(config)

        self.rooms = RoomManager()
        self.bookings = BookingManager(llm_client=self.llm)
        self.cleaning = CleaningManager(
            config=config,
            api_client=self.api,
            room_manager=self.rooms,
            booking_manager=self.bookings,
            activity_feed=self.feed,
        )
        self.maintenance = MaintenanceManager(
            config=config,
            api_client=self.api,
            room_manager=self.rooms,
            booking_manager=self.bookings,
            activity_feed=self.feed,
        )
        self.messages = MessageManager(
            config=config,
            api_client=self.api,
            booking_manager=self.bookings,
            maintenance_manager=self.maintenance,
            llm_client=self.llm,
            activity_feed=self.feed,
            room_manager=self.rooms,
        )
        self.notices = NoticeManager(
            config=config,
            api_client=self.api,
            room_manager=self.rooms,
            booking_manager=self.bookings,
            maintenance_manager=self.maintenance,
            llm_client=self.llm,
            activity_feed=self.feed,
        )
        self.decision_engine = DecisionEngine(
            config=config,
            api_client=self.api,
            room_manager=self.rooms,
            booking_manager=self.bookings,
            cleaning_manager=self.cleaning,
            maintenance_manager=self.maintenance,
            message_manager=self.messages,
            notice_manager=self.notices,
            activity_feed=self.feed,
        )
        self.events = EventManager(
            api_client=self.api,
            clock=self.clock,
            room_manager=self.rooms,
            booking_manager=self.bookings,
            on_cleaning_finished=self.cleaning.handle_cleaning_finished,
            on_repair_finished=self.maintenance.handle_repair_finished,
            on_message_received=self.messages.ingest_event,
            on_notice_received=self.notices.ingest_event,
        )

        self._stop_requested = False
        self._last_status: dict[str, Any] = {}
        self._last_reconcile_mono: float = 0.0
        self._last_cycle_warnings: list[str] = []
        self._day_finished = False
        self._session_active = False
        self._last_session_hotel_time: Optional[Any] = None

    def request_stop(self) -> None:
        self._stop_requested = True

    def reset_session_state(self, status_payload: Optional[dict[str, Any]] = None) -> None:
        """Reset cursor and all operational caches for a new practice session (preserving logs)."""
        raw_time = status_payload.get("hotel_time") if isinstance(status_payload, dict) else None
        self.clock.reset(raw_time)
        self.events.reset()
        self.rooms.reset()
        self.bookings.reset()
        self.cleaning.reset()
        self.maintenance.reset()
        self.messages.reset()
        self.notices.reset()
        self.decision_engine.reset()
        self._last_reconcile_mono = 0.0
        self._last_cycle_warnings.clear()
        self._day_finished = False
        logger.info("Session state reset for new hotel session (cursor=0, hotel_time=%s)", raw_time)

    def reconcile_state(self, include_status: bool = True) -> None:
        """Fetch fresh rooms, bookings, and status from the API."""
        if include_status:
            self._last_status = self.api.get_status()
            self._day_finished = is_hotel_day_finished(self._last_status)
            if self._day_finished:
                return
        raw_rooms = self.api.get_rooms()
        self.rooms.sync_from_api(raw_rooms, self.clock.now)
        room_occupants = {
            r.occupied_by: r.room
            for r in self.rooms.all_rooms()
            if r.occupied_by
        }
        raw_bookings = self.api.get_bookings()
        self.bookings.sync_from_api(raw_bookings, self.clock.now, room_occupants=room_occupants)
        self._last_reconcile_mono = time.monotonic()

    def startup_sync(self) -> None:
        """Check GET /status first, reset for new sessions, load state, and catch up events."""
        self._last_status = self.api.get_status()
        if is_hotel_day_finished(self._last_status):
            self._day_finished = True
            self._session_active = False
            logger.info("GET /status reported finished=true on startup; stopping without polling events.")
            self.feed.record(
                "INFO",
                "system",
                "Hotel day already finished (status.finished=true); skipping event polling",
                hotel_time=format_hhmm(self.clock.now),
            )
            return

        new_time = parse_hotel_time(self._last_status.get("hotel_time"))
        time_went_backwards = (
            self._last_session_hotel_time is not None
            and new_time is not None
            and new_time < self._last_session_hotel_time
        )
        has_prior_state = bool(
            self._session_active
            or self._day_finished
            or self.events.last_event_id != 0
            or self.rooms.rooms
            or self.bookings.bookings
            or time_went_backwards
        )
        if has_prior_state:
            self.reset_session_state(status_payload=self._last_status)

        self._session_active = True
        if new_time is not None:
            self._last_session_hotel_time = new_time

        self.reconcile_state(include_status=False)
        self.events.poll_and_process()
        self.feed.record(
            "INFO",
            "system",
            f"Connected & synced: {len(self.rooms.all_rooms())} rooms, "
            f"{len(self.bookings.active_bookings())} active bookings, "
            f"cursor={self.events.last_event_id}",
            hotel_time=format_hhmm(self.clock.now),
        )

    def run_cycle(self) -> DecisionCycleResult:
        """Check /status before polling /events, then reconcile and execute decisions."""
        self._last_status = self.api.get_status()
        parsed_time = parse_hotel_time(self._last_status.get("hotel_time"), reference=self.clock.now)
        if parsed_time is not None:
            self._last_session_hotel_time = parsed_time

        if is_hotel_day_finished(self._last_status):
            self._day_finished = True
            self._session_active = False
            logger.info("Hotel day finished (status.finished=true); stopping polling and scheduling.")
            self.feed.record(
                "INFO",
                "system",
                "Hotel day finished (finished=true); stopping gracefully",
                hotel_time=format_hhmm(self.clock.now),
            )
            return DecisionCycleResult()

        now_mono = time.monotonic()
        new_events = self.events.poll_and_process()

        need_reconcile = (
            (now_mono - self._last_reconcile_mono) >= self.config.reconcile_interval_sec
            or any(ev.event_type in ("cleaning.finished", "repair.finished") for ev in new_events)
        )
        if need_reconcile:
            self.reconcile_state(include_status=False)

        result = self.decision_engine.evaluate_and_act(self.clock.now)
        self._last_cycle_warnings = result.warnings

        if result.reconcile_needed and not self._stop_requested and not self._day_finished:
            self.reconcile_state(include_status=False)
            # Re-evaluate immediately with fresh state if uncertain POST or verification settled
            result = self.decision_engine.evaluate_and_act(self.clock.now)
            self._last_cycle_warnings = result.warnings

        return result

    def build_dashboard(self) -> Layout:
        """Render live operational state as a Rich Layout."""
        now = self.clock.now
        health = self.api.health
        report = self.decision_engine.generate_performance_report(now)

        # Header
        conn_style = "bold green" if health.connected else "bold red"
        conn_label = "CONNECTED" if health.connected else f"RECONNECTING ({health.consecutive_failures})"
        header_text = Text()
        header_text.append("AZZURRO HOTELS AUTONOMOUS OPERATIONS  |  ", style="bold cyan")
        header_text.append(f"Hotel Time: {format_hotel_time(now)}  |  ", style="bold white")
        header_text.append(f"API: {conn_label}  |  ", style=conn_style)
        header_text.append(f"Event Cursor: #{self.events.last_event_id}  |  ", style="yellow")
        header_text.append(f"Est. Score: {report['estimated_total_score']}/100", style="bold green")

        # Room summary table
        room_table = Table(title="Rooms (20-Room Inventory)", expand=True, show_lines=False)
        room_table.add_column("Room", style="cyan", no_wrap=True)
        room_table.add_column("Type", no_wrap=True)
        room_table.add_column("State", no_wrap=True)
        room_table.add_column("Clean", no_wrap=True)
        room_table.add_column("Ops / Notes")

        restricted_map = self.notices.restricted_rooms_map(now)
        for r in self.rooms.all_rooms():
            if r.room in restricted_map:
                state_str = f"[magenta]NOTICE <={format_hhmm(restricted_map[r.room])}[/]"
            elif r.is_occupied:
                state_str = f"[blue]Occ: {str(r.occupied_by)[:14]}[/]"
            elif r.reserved_for_booking_id:
                state_str = "[cyan]Reserved[/]"
            else:
                state_str = "[green]Free[/]"

            if r.is_cleaning:
                clean_str = "[yellow]Cleaning[/]"
            elif r.clean:
                clean_str = "[green]Clean[/]"
            else:
                clean_str = "[red]Dirty[/]"

            notes: list[str] = []
            if r.floor == 1:
                notes.append("Step-Free")
            if r.repair_in_progress:
                notes.append("[yellow]Repairing[/]")
            elif r.repair_needed:
                notes.append("[red]SafetyFix[/]" if r.repair_safety else "[red]NeedsFix[/]")
            room_table.add_row(str(r.room), r.room_type, state_str, clean_str, ", ".join(notes))

        # Queues & metrics table
        ops_table = Table(title="Operations & Queues", expand=True)
        ops_table.add_column("Subsystem", style="bold")
        ops_table.add_column("Status / Queue")

        active_bookings = self.bookings.active_bookings()
        pending_arrivals = [b for b in active_bookings if b.room is None]
        clean_pending = self.cleaning.pending_tasks(now)
        rep_pending = self.maintenance.pending_tasks(now)
        msg_pending = self.messages.pending_messages()
        active_notices = self.notices.active_notices(now)

        ops_table.add_row(
            "Bookings",
            f"Active: {len(active_bookings)} | Unassigned Arrivals: {len(pending_arrivals)} | Assigned: {self.decision_engine.assignments_completed}",
        )
        ops_table.add_row(
            "Housekeeping",
            f"Active Cleaners: {self.cleaning.active_cleaners_count(now)}/{self.config.cleaner_count} | "
            f"Queued: {len(clean_pending)} | Done: {self.cleaning.completed_count}",
        )
        ops_table.add_row(
            "Maintenance",
            f"Active Repair Room: {self.maintenance.active_repair_room(now) or 'Idle'} | "
            f"Queued: {len(rep_pending)} | Done: {self.maintenance.completed_count}",
        )
        ops_table.add_row(
            "Messages",
            f"Unanswered: {len(msg_pending)} | Replied: {self.messages.replied_count} | Failed: {self.messages.failed_count}",
        )
        ops_table.add_row(
            "Notices",
            f"Active: {len(active_notices)} | Verified On-Time: {self.notices.notices_verified_on_time} | Relocations: {self.notices.relocations_completed}",
        )
        ops_table.add_row(
            "API Stats",
            f"Requests: {health.total_requests} | Failures: {health.failed_requests} | 429s: {health.rate_limit_hits}",
        )

        # Activity & warnings
        log_lines: list[str] = []
        if self._last_cycle_warnings:
            log_lines.append("[bold red]DEADLINE WARNINGS:[/]")
            for w in self._last_cycle_warnings[:4]:
                log_lines.append(f"  ! {w}")
        log_lines.append("[bold cyan]RECENT ACTIONS:[/]")
        for entry in self.feed.recent(8):
            color = "red" if entry.level in ("ERROR", "CRITICAL") else ("yellow" if entry.level == "WARNING" else "white")
            log_lines.append(f"  [{color}][{entry.hotel_time}] [{entry.category}] {entry.message}[/]")

        layout = Layout()
        layout.split_column(
            Layout(Panel(header_text), size=3),
            Layout(name="body"),
            Layout(Panel("\n".join(log_lines) or "Waiting for events...", title="Live Feed & Warnings"), size=14),
        )
        layout["body"].split_row(
            Layout(room_table, ratio=3),
            Layout(ops_table, ratio=2),
        )
        return layout

    def save_report(self) -> Path:
        report = self.decision_engine.generate_performance_report(self.clock.now)
        if self._last_status:
            report["api_status_snapshot"] = self._last_status
        out_path = self.config.log_dir / "performance_report.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        return out_path

    def run_forever(self, use_tui: bool = True, max_cycles: Optional[int] = None) -> None:
        """Run the autonomous control loop until hotel day finishes or interrupted."""
        console = Console()
        self._stop_requested = False
        self._day_finished = False

        def _sig_handler(signum: int, frame: Any) -> None:
            self.request_stop()

        signal.signal(signal.SIGINT, _sig_handler)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _sig_handler)

        # Initial connection & sync with retry loop on transient network issues
        backoff = 2.0
        while not self._stop_requested and not self._day_finished:
            try:
                self.startup_sync()
                break
            except SessionFinishedError as exc:
                self._day_finished = True
                self._session_active = False
                logger.info("Session already finished on startup: %s", exc)
                self.feed.record("INFO", "system", "Hotel day finished (HTTP 410)", hotel_time=format_hhmm(self.clock.now))
                break
            except AuthenticationError as exc:
                console.print(f"[bold red]Authentication error:[/] {exc}")
                raise
            except HotelApiError as exc:
                console.print(f"[yellow]Initial connection failed ({exc}); retrying in {backoff:.0f}s...[/]")
                time.sleep(backoff)
                backoff = min(backoff * 2.0, 15.0)

        cycles = 0
        backoff = 2.0

        if use_tui and not self._day_finished and not self._stop_requested:
            with Live(self.build_dashboard(), console=console, refresh_per_second=2, screen=False) as live:
                while not self._stop_requested and not self._day_finished:
                    try:
                        self.run_cycle()
                        backoff = 2.0
                    except SessionFinishedError as exc:
                        self._day_finished = True
                        self._session_active = False
                        logger.info("Stopping gracefully: %s", exc)
                        self.feed.record("INFO", "system", "Hotel day finished (HTTP 410); stopping gracefully", hotel_time=format_hhmm(self.clock.now))
                        live.update(self.build_dashboard())
                        break
                    except AuthenticationError as exc:
                        self.feed.record("CRITICAL", "auth", str(exc), hotel_time=format_hhmm(self.clock.now))
                        live.update(self.build_dashboard())
                        break
                    except HotelApiError as exc:
                        self.feed.record("WARNING", "api", f"API error: {exc}; backing off {backoff:.0f}s", hotel_time=format_hhmm(self.clock.now))
                        live.update(self.build_dashboard())
                        time.sleep(backoff)
                        backoff = min(backoff * 2.0, 15.0)
                        continue
                    live.update(self.build_dashboard())
                    cycles += 1
                    if max_cycles is not None and cycles >= max_cycles:
                        break
                    if not self._day_finished and not self._stop_requested:
                        time.sleep(self.config.poll_interval_sec)
        elif not self._day_finished and not self._stop_requested:
            while not self._stop_requested and not self._day_finished:
                try:
                    result = self.run_cycle()
                    backoff = 2.0
                    logger.info(
                        "Cycle %d | hotel_time=%s | assigned=%d | clean=%d | repair=%d | replies=%d",
                        cycles + 1,
                        format_hhmm(self.clock.now),
                        result.rooms_assigned,
                        result.cleanings_dispatched,
                        result.repairs_dispatched,
                        result.safety_replies_sent + result.routine_replies_sent,
                    )
                except SessionFinishedError as exc:
                    self._day_finished = True
                    self._session_active = False
                    logger.info("Stopping gracefully: %s", exc)
                    self.feed.record("INFO", "system", "Hotel day finished (HTTP 410); stopping gracefully", hotel_time=format_hhmm(self.clock.now))
                    break
                except AuthenticationError as exc:
                    logger.critical("Authentication error: %s", exc)
                    break
                except HotelApiError as exc:
                    logger.warning("API error (%s); reconnecting in %.0fs", exc, backoff)
                    time.sleep(backoff)
                    backoff = min(backoff * 2.0, 15.0)
                    continue
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                if not self._day_finished and not self._stop_requested:
                    time.sleep(self.config.poll_interval_sec)

        report_path = self.save_report()
        summary = self.decision_engine.format_performance_report(self.clock.now)
        logger.info("Final performance summary:\n%s", summary)
        console.print("\n" + summary)
        if self._last_status:
            console.print(f"\nAPI /status snapshot: {json.dumps(self._last_status, default=str)}")
        console.print(f"\nSaved detailed report to: {report_path}")
