"""Tests for events, cancellations, housekeeping, maintenance, and guest messages."""

from __future__ import annotations

from api_client import HotelApiClient
from scheduler import HotelScheduler
from time_utils import HotelClock


def _make_scheduler(test_config, mock_session) -> HotelScheduler:
    clock = HotelClock(mock_session.now)
    api = HotelApiClient(test_config, clock, session=mock_session, sleep_fn=lambda _: None)
    return HotelScheduler(test_config, api_client=api, clock=clock)


def test_duplicate_booking_events_and_pagination(test_config, mock_session):
    """Paginated and duplicate booking.created / guest.arrived events must not double-assign."""
    mock_session.page_size = 1
    booking_payload = {
        "booking_id": "B_PAG_1",
        "guest": "Elena",
        "room_type": "single",
        "step_free": False,
        "nights": 2,
        "status": "confirmed",
        "arrival_time": mock_session.iso_now(),
    }
    mock_session.bookings["B_PAG_1"] = dict(booking_payload)
    mock_session.add_event(1, "booking.created", booking_payload)
    # Duplicate event_id=1 + arrived event_id=2
    mock_session.add_event(1, "booking.created", booking_payload)
    mock_session.add_event(2, "guest.arrived", {"booking_id": "B_PAG_1"})

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    assert sched.events.last_event_id == 2
    assert sched.events.total_processed == 2
    assign_calls = [body for path, body in mock_session.post_calls if path == "/assign"]
    assert len(assign_calls) == 1
    assert assign_calls[0]["booking_id"] == "B_PAG_1"


def test_guest_cancellation_and_stale_snapshot(test_config, mock_session):
    """Cancelled bookings must never be assigned or resurrected by stale GET /bookings."""
    b = mock_session.add_booking(booking_id="B_CANCEL", guest="Bob", room_type="double", status="confirmed")
    mock_session.add_event(1, "booking.cancelled", {"booking_id": "B_CANCEL"})

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    # Even if stale hourly /bookings still says confirmed, event cancellation wins
    mock_session.bookings["B_CANCEL"]["status"] = "confirmed"
    sched.reconcile_state()
    sched.run_cycle()

    assert sched.bookings.get("B_CANCEL").cancelled is True
    assert not any(path == "/assign" and body["booking_id"] == "B_CANCEL" for path, body in mock_session.post_calls)


def test_checkout_cleaning_capacity_and_verification(test_config, mock_session):
    """Checkout marks rooms dirty, dispatches at most 2 cleaners, and avoids occupied rooms."""
    for r_num in (201, 202, 203):
        mock_session.rooms[r_num]["occupied_by"] = f"Guest{r_num}"
    # Room 204 occupied and dirty edge case: cleaner must NEVER enter occupied room
    mock_session.rooms[204]["occupied_by"] = "StillInside"
    mock_session.rooms[204]["clean"] = False

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()

    # Check out 201, 202, 203 via events
    for idx, r_num in enumerate((201, 202, 203), start=1):
        mock_session.rooms[r_num]["occupied_by"] = None
        mock_session.rooms[r_num]["clean"] = False
        mock_session.add_event(idx, "guest.checked_out", {"room": r_num})

    sched.run_cycle()

    clean_calls = [body["room"] for path, body in mock_session.post_calls if path == "/clean"]
    assert len(clean_calls) == 2  # Max 2 cleaners!
    assert 204 not in clean_calls  # Never clean occupied room!

    # Complete one cleaning -> 3rd room should dispatch on next cycle
    finished_room = clean_calls[0]
    mock_session.advance_minutes(30)
    mock_session.rooms[finished_room]["clean"] = True
    mock_session.rooms[finished_room]["cleaner_inside"] = False
    mock_session.add_event(10, "cleaning.finished", {"room": finished_room})

    sched.run_cycle()
    clean_calls_after = [body["room"] for path, body in mock_session.post_calls if path == "/clean"]
    assert len(clean_calls_after) == 3
    assert set(clean_calls_after) == {201, 202, 203}


def test_safety_and_refund_escalation_and_duplicate_message_prevention(test_config, mock_session):
    """Safety & refund messages set escalate=True, never promise refunds, and never reply twice."""
    mock_session.add_booking(booking_id="B_M1", guest="Liam", room_type="double", room=203, status="checked_in")
    mock_session.rooms[203]["occupied_by"] = "Liam"

    mock_session.add_event(
        1,
        "message.received",
        {
            "message_id": "MSG_SAFE",
            "booking_id": "B_M1",
            "guest": "Liam",
            "room": 203,
            "text": "There are sparks coming from the bathroom electrical outlet!",
        },
    )
    mock_session.add_event(
        2,
        "message.received",
        {
            "message_id": "MSG_REFUND",
            "guest": "Nora",
            "text": "My room was noisy last night, I want a refund please.",
        },
    )
    mock_session.add_event(
        3,
        "message.received",
        {
            "message_id": "MSG_INFO",
            "guest": "Maya",
            "text": "What time is breakfast served? Also we will have a late arrival.",
        },
    )

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    # Duplicate message event arrives later -> must NOT trigger another /reply
    mock_session.add_event(
        4,
        "message.received",
        {
            "message_id": "MSG_SAFE",
            "booking_id": "B_M1",
            "guest": "Liam",
            "room": 203,
            "text": "There are sparks coming from the bathroom electrical outlet!",
        },
    )
    sched.run_cycle()

    replies = [body for path, body in mock_session.post_calls if path == "/reply"]
    assert len(replies) == 3
    by_id = {r["message_id"]: r for r in replies}

    # Safety message replied first, escalate=True, includes safety topic
    assert replies[0]["message_id"] == "MSG_SAFE"
    assert by_id["MSG_SAFE"]["escalate"] is True
    assert "safety" in by_id["MSG_SAFE"]["topics"]

    # Refund message: escalate=True, topics include noise + refund, NO refund promise
    assert by_id["MSG_REFUND"]["escalate"] is True
    assert set(["noise", "refund"]).issubset(set(by_id["MSG_REFUND"]["topics"]))
    assert "will refund" not in by_id["MSG_REFUND"]["text"].lower()
    assert "manager" in by_id["MSG_REFUND"]["text"].lower()

    # Routine question + late_arrival: escalate=False
    assert by_id["MSG_INFO"]["escalate"] is False
    assert set(["late_arrival", "question"]).issubset(set(by_id["MSG_INFO"]["topics"]))


def test_maintenance_single_person_and_safety_relocation(test_config, mock_session):
    """Safety repair in occupied room relocates guest first; routine repair respects 1-person capacity."""
    mock_session.add_booking(booking_id="B_OCC1", guest="Liam", room_type="double", room=203, status="checked_in")
    mock_session.rooms[203]["occupied_by"] = "Liam"

    mock_session.add_event(
        1,
        "message.received",
        {
            "message_id": "MSG_SPARK",
            "booking_id": "B_OCC1",
            "room": 203,
            "text": "Help! Smoke and sparks from wall outlet in room 203!",
        },
    )
    mock_session.add_event(
        2,
        "message.received",
        {
            "message_id": "MSG_TAP",
            "room": 301,
            "text": "The sink faucet is broken in room 301.",
        },
    )

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    # Guest Liam must be relocated out of unsafe room 203 first
    assert mock_session.bookings["B_OCC1"]["room"] != 203
    assert mock_session.rooms[203]["occupied_by"] is None

    # Only 1 repair dispatched at a time, and safety room 203 goes BEFORE routine room 301!
    repair_calls = [body["room"] for path, body in mock_session.post_calls if path == "/repair"]
    assert repair_calls == [203]


def test_bookings_pagination_and_seq_next_event_cursor_and_occupied_by_id(test_config, mock_session):
    """Supports GET /bookings?page=N, UUID event_id + seq/next cursors, and occupied_by == booking_id."""
    from tests.conftest import MockResponse

    b1 = {
        "booking_id": "B_P1",
        "guest": "PageOne",
        "room_type": "single",
        "status": "checked_in",
        "room": None,
        "arrival_time": mock_session.iso_now(),
    }
    b2 = {
        "booking_id": "B_P2",
        "guest": "PageTwo",
        "room_type": "double",
        "status": "arrived",
        "room": None,
        "arrival_time": mock_session.iso_now(),
    }
    mock_session.bookings["B_P1"] = b1
    mock_session.bookings["B_P2"] = b2
    # Simulate /rooms reporting occupied_by as booking_id "B_P1"
    mock_session.rooms[205]["occupied_by"] = "B_P1"

    orig_get = mock_session.get

    def _custom_get(url, params=None, **kwargs):
        path = "/" + url.split("/api/hotel/v1/")[-1]
        if path == "/bookings":
            page = int((params or {}).get("page", 1))
            if page == 1:
                return MockResponse(200, {"hotel_time": mock_session.iso_now(), "bookings": [b1], "pages": 2})
            return MockResponse(200, {"hotel_time": mock_session.iso_now(), "bookings": [b2], "pages": 2})
        if path == "/events":
            after = int((params or {}).get("after", 0))
            if after == 0:
                return MockResponse(
                    200,
                    {
                        "hotel_time": mock_session.iso_now(),
                        "events": [
                            {
                                "event_id": "uuid-ev-1",
                                "seq": 5,
                                "type": "notice",
                                "occurred_at": mock_session.iso_now(),
                                "data": {"text": "Room 205 must be empty and clean by 17:08 for 1 hour."},
                            }
                        ],
                        "next": 5,
                    },
                )
            return MockResponse(200, {"hotel_time": mock_session.iso_now(), "events": [], "next": 5})
        return orig_get(url, params=params, **kwargs)

    mock_session.get = _custom_get  # type: ignore[method-assign]
    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    # Both paginated bookings synced
    assert sched.bookings.get("B_P1") is not None
    assert sched.bookings.get("B_P2") is not None
    # B_P2 arrived and got assigned
    assert mock_session.bookings["B_P2"]["room"] is not None
    # Event cursor updated via seq/next to 5 (integer) instead of UUID string
    assert sched.events.last_event_id == 5
    # B_P1 occupied room 205 via occupied_by == "B_P1" and was relocated cleanly!
    assert mock_session.bookings["B_P1"]["room"] is not None
    assert mock_session.bookings["B_P1"]["room"] != 205


def test_reply_503_retries_after_cooldown_and_relocation_cleaning_priority(test_config, mock_session, monkeypatch):
    """POST /reply recovers from transient 503; dirty family room gets Tier-0 cleaning for safety relocation."""
    from tests.conftest import MockResponse

    # Occupy 105, 205, 305; make 405 dirty alongside 102 and 104
    for r in (105, 205, 305):
        mock_session.rooms[r]["occupied_by"] = f"B_{r}"
    mock_session.add_booking(booking_id="B_105", guest="Kavya", room_type="family", room=105, status="in_house")
    mock_session.add_booking(booking_id="B_205", guest="Yusuf", room_type="family", room=205, status="in_house")
    mock_session.add_booking(booking_id="B_305", guest="Ines", room_type="family", room=305, status="in_house")
    for r in (102, 104, 405):
        mock_session.rooms[r]["clean"] = False

    # Same-batch duplicate event E1 + safety message on 105 + late-arrival M102
    mock_session.add_event(
        1,
        "message.received",
        {"message_id": "M101", "booking_id": "B_105", "room": 105, "text": "Burning smell from power socket!"},
    )
    mock_session.add_event(
        1,
        "message.received",
        {"message_id": "M101", "booking_id": "B_105", "room": 105, "text": "Burning smell from power socket!"},
    )
    mock_session.add_event(
        2,
        "message.received",
        {"message_id": "M102", "guest": "Elena", "text": "We will arrive late tonight."},
    )

    # First /reply for M102 hits 503
    orig_post = mock_session.post
    m102_hits = {"count": 0}

    def _post_with_503(url, json=None, **kwargs):
        if url.endswith("/reply") and json and json.get("message_id") == "M102" and m102_hits["count"] == 0:
            m102_hits["count"] += 1
            mock_session.post_calls.append(("/reply", json))
            return MockResponse(503, {"error": "The hotel system is not responding."})
        return orig_post(url, json=json, **kwargs)

    mock_session.post = _post_with_503  # type: ignore[method-assign]
    now_mono = [100.0]
    monkeypatch.setattr("message_manager._monotonic", lambda: now_mono[0])

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    # 405 must be prioritized ahead of 102/104 because B_105 needs family relocation!
    clean_rooms = [body["room"] for path, body in mock_session.post_calls if path == "/clean"]
    assert 405 in clean_rooms

    # Advance monotonic clock past 4s cooldown and re-run -> M102 retry succeeds!
    now_mono[0] = 110.0
    sched.run_cycle()
    replied_ids = [body["message_id"] for path, body in mock_session.post_calls if path == "/reply"]
    assert "M101" in replied_ids
    assert replied_ids.count("M101") == 1  # Intra-batch duplicate deduplicated!
    assert sched.messages.messages["M102"].replied is True


def test_stale_hourly_bookings_never_reverts_room_or_triggers_reassignment(test_config, mock_session):
    """Hourly /bookings snapshot lag (>10m) must not revert assigned room or trigger duplicate /assign."""
    mock_session.add_booking(
        booking_id="B_HOURLY",
        guest="Elena",
        room_type="double",
        status="expected",
        room=None,
    )
    mock_session.add_event(1, "guest.arrived", {"booking_id": "B_HOURLY"})

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    assigned_room = mock_session.bookings["B_HOURLY"]["room"]
    assert assigned_room is not None

    # Simulate stale hourly /bookings report 30 minutes later still showing status='expected', room=None
    # while real-time /rooms shows occupied_by == 'B_HOURLY' (or guest name)
    mock_session.advance_minutes(30)
    mock_session.bookings["B_HOURLY"]["status"] = "expected"
    mock_session.bookings["B_HOURLY"]["room"] = None
    mock_session.rooms[assigned_room]["occupied_by"] = "B_HOURLY"

    sched.reconcile_state()
    sched.run_cycle()

    assign_calls = [body for path, body in mock_session.post_calls if path == "/assign" and body["booking_id"] == "B_HOURLY"]
    assert len(assign_calls) == 1
    assert sched.bookings.get("B_HOURLY").room == assigned_room
