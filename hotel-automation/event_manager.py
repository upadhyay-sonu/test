"""Event polling, deduplication, pagination, and dispatch engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any, Callable, Optional

from api_client import HotelApiClient
from booking_manager import BookingManager
from room_manager import RoomManager, parse_room_int
from time_utils import HotelClock, parse_hotel_time

logger = logging.getLogger("hotel_automation.events")


@dataclass
class ProcessedEvent:
    """Normalized event envelope."""

    event_id: str
    numeric_id: Optional[int]
    seq: Optional[int]
    event_type: str
    occurred_at: datetime
    data: dict[str, Any]


def _parse_event_id(raw_id: Any) -> tuple[str, Optional[int]]:
    if raw_id is None:
        return "", None
    s = str(raw_id).strip()
    try:
        return s, int(s)
    except ValueError:
        return s, None


class EventManager:
    """Continuously polls GET /events?after=LAST_EVENT_ID without skipping or duplicating."""

    def __init__(
        self,
        api_client: HotelApiClient,
        clock: HotelClock,
        room_manager: RoomManager,
        booking_manager: BookingManager,
        on_cleaning_finished: Optional[Callable[[int, datetime], None]] = None,
        on_repair_finished: Optional[Callable[[int, datetime], None]] = None,
        on_message_received: Optional[Callable[[dict[str, Any], datetime], None]] = None,
        on_notice_received: Optional[Callable[[dict[str, Any], datetime], None]] = None,
        on_event_logged: Optional[Callable[[ProcessedEvent], None]] = None,
    ) -> None:
        self._api = api_client
        self._clock = clock
        self._rooms = room_manager
        self._bookings = booking_manager
        self._on_cleaning_finished = on_cleaning_finished
        self._on_repair_finished = on_repair_finished
        self._on_message_received = on_message_received
        self._on_notice_received = on_notice_received
        self._on_event_logged = on_event_logged

        self._last_event_id: int | str = 0
        self._seen_ids: set[str] = set()
        self._total_processed: int = 0

    @property
    def last_event_id(self) -> int | str:
        return self._last_event_id

    @property
    def total_processed(self) -> int:
        return self._total_processed

    def reset(self) -> None:
        self._last_event_id = 0
        self._seen_ids.clear()
        self._total_processed = 0

    def poll_and_process(self, max_pages: int = 10) -> list[ProcessedEvent]:
        """Fetch all available new events (paginated) and dispatch them in order."""
        dispatched: list[ProcessedEvent] = []

        for _ in range(max_pages):
            raw_events, meta = self._api.get_events(after=self._last_event_id)
            if not raw_events:
                break

            parsed_batch: list[ProcessedEvent] = []
            batch_seen: set[str] = set()
            max_seq_in_batch: Optional[int] = None
            for raw in raw_events:
                raw_seq = raw.get("seq")
                seq_num: Optional[int] = None
                if raw_seq is not None:
                    try:
                        seq_num = int(raw_seq)
                        max_seq_in_batch = seq_num if max_seq_in_batch is None else max(max_seq_in_batch, seq_num)
                    except (TypeError, ValueError):
                        seq_num = None

                ev_id_str, ev_num_id = _parse_event_id(raw.get("event_id") or raw.get("id") or seq_num)
                if not ev_id_str:
                    logger.warning("Skipping malformed event without event_id: %s", raw)
                    continue
                if ev_id_str in self._seen_ids or ev_id_str in batch_seen:
                    # Advance cursor safely if numeric ID/seq is newer even on duplicate payload
                    self._advance_cursor(ev_id_str, seq_num if seq_num is not None else ev_num_id)
                    continue
                batch_seen.add(ev_id_str)

                ev_type = str(raw.get("type") or "").strip().lower()
                occurred_at = (
                    parse_hotel_time(raw.get("occurred_at"), reference=self._clock.now)
                    or self._clock.now
                )
                data = raw.get("data")
                if not isinstance(data, dict):
                    data = {"raw_data": data} if data is not None else {}

                parsed_batch.append(
                    ProcessedEvent(
                        event_id=ev_id_str,
                        numeric_id=ev_num_id,
                        seq=seq_num,
                        event_type=ev_type,
                        occurred_at=occurred_at,
                        data=data,
                    )
                )

            # Sort by seq or numeric ID ascending so out-of-order responses never skip earlier events
            parsed_batch.sort(
                key=lambda e: (
                    e.seq is None,
                    e.seq or 0,
                    e.numeric_id is None,
                    e.numeric_id or 0,
                    e.event_id,
                )
            )

            prev_cursor = self._last_event_id
            for ev in parsed_batch:
                self._dispatch_event(ev)
                self._seen_ids.add(ev.event_id)
                self._advance_cursor(ev.event_id, ev.seq if ev.seq is not None else ev.numeric_id)
                self._total_processed += 1
                dispatched.append(ev)

            if "next" in meta and meta.get("next") is not None:
                try:
                    next_cursor = int(meta["next"])
                    if isinstance(self._last_event_id, int) and next_cursor > self._last_event_id:
                        self._last_event_id = next_cursor
                    elif not isinstance(self._last_event_id, int):
                        self._last_event_id = next_cursor
                except (TypeError, ValueError):
                    pass
            elif max_seq_in_batch is not None and isinstance(self._last_event_id, int):
                if max_seq_in_batch > self._last_event_id:
                    self._last_event_id = max_seq_in_batch

            has_more = meta.get("has_more")
            if has_more is False:
                break
            if has_more is None and self._last_event_id == prev_cursor:
                break
            if not parsed_batch and self._last_event_id == prev_cursor:
                break

        return dispatched

    def _advance_cursor(self, ev_id_str: str, ev_num_id: Optional[int]) -> None:
        if ev_num_id is not None and isinstance(self._last_event_id, int):
            if ev_num_id > self._last_event_id:
                self._last_event_id = ev_num_id
        else:
            self._last_event_id = ev_id_str

    def _dispatch_event(self, ev: ProcessedEvent) -> None:
        logger.info("Event #%s [%s] at %s", ev.event_id, ev.event_type, ev.occurred_at.isoformat())
        t = ev.event_type
        d = ev.data
        ts = ev.occurred_at

        if t == "booking.created":
            self._bookings.handle_booking_created(d, ts)
        elif t == "booking.changed":
            self._bookings.handle_booking_changed(d, ts)
        elif t == "booking.cancelled":
            booking = self._bookings.handle_booking_cancelled(d, ts)
            if booking is not None and booking.room is not None:
                room_state = self._rooms.get(booking.room)
                if room_state is not None and not room_state.is_occupied:
                    self._rooms.release_reservation(booking.room, booking.booking_id)
        elif t == "guest.arrived":
            booking = self._bookings.handle_guest_arrived(d, ts)
            if booking is not None and booking.room is not None:
                self._rooms.mark_occupied(booking.room, booking.guest, booking.booking_id)
        elif t == "guest.checked_out":
            _, room_num = self._bookings.handle_guest_checked_out(d, ts)
            if room_num is not None:
                self._rooms.mark_checked_out(room_num, ts)
        elif t == "cleaning.finished":
            room_num = parse_room_int(d.get("room"))
            if room_num is not None:
                self._rooms.mark_cleaning_finished(room_num)
                if self._on_cleaning_finished is not None:
                    self._on_cleaning_finished(room_num, ts)
        elif t == "repair.finished":
            room_num = parse_room_int(d.get("room"))
            if room_num is not None:
                self._rooms.mark_repair_finished(room_num)
                if self._on_repair_finished is not None:
                    self._on_repair_finished(room_num, ts)
        elif t == "message.received":
            if self._on_message_received is not None:
                payload = dict(d)
                payload.setdefault("_event_id", ev.event_id)
                self._on_message_received(payload, ts)
        elif t == "notice":
            if self._on_notice_received is not None:
                payload = dict(d)
                payload.setdefault("_event_id", ev.event_id)
                self._on_notice_received(payload, ts)
        else:
            logger.warning("Unhandled event type %s (event_id=%s): %s", t, ev.event_id, d)

        if self._on_event_logged is not None:
            self._on_event_logged(ev)
