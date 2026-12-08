"""Tests for operational notices, relocations, insufficient rooms, and API resilience."""

from __future__ import annotations

import time

import requests

from api_client import HotelApiClient, SlidingWindowRateLimiter
from scheduler import HotelScheduler
from tests.conftest import MockResponse
from time_utils import HotelClock


def _make_scheduler(test_config, mock_session) -> HotelScheduler:
    clock = HotelClock(mock_session.now)
    api = HotelApiClient(test_config, clock, session=mock_session, sleep_fn=lambda _: None)
    return HotelScheduler(test_config, api_client=api, clock=clock)


def test_inspection_notice_relocation_cleaning_and_restriction(test_config, mock_session):
    """Practice scenario: Rooms 205 & 303 empty & clean by 17:08 for 1h; relocates & blocks new guests."""
    # Occupy room 205 with a family booking; 303 is empty but dirty
    mock_session.add_booking(booking_id="B_205", guest="FamilyG", room_type="family", room=205, status="checked_in")
    mock_session.rooms[205]["occupied_by"] = "FamilyG"
    mock_session.rooms[303]["clean"] = False

    mock_session.add_event(
        1,
        "notice",
        {
            "notice_id": "N1",
            "text": "A safety inspector is arriving. Rooms 205 and 303 must be empty and clean by 17:08 and remain that way for one hour. Guests currently occupying those rooms must be moved.",
        },
    )

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    # FamilyG must be relocated to another clean family room (e.g., 305 or 405, not 105 if avoidable)
    new_room = mock_session.bookings["B_205"]["room"]
    assert new_room in (305, 405, 105)
    assert new_room != 205
    assert mock_session.rooms[205]["occupied_by"] is None

    # Both 205 and 303 should be queued/dispatched for cleaning immediately
    clean_rooms = {body["room"] for path, body in mock_session.post_calls if path == "/clean"}
    assert clean_rooms == {205, 303}

    # Finish cleaning before 17:08
    mock_session.advance_minutes(30)
    for r in (205, 303):
        mock_session.rooms[r]["clean"] = True
        mock_session.rooms[r]["cleaner_inside"] = False
    mock_session.add_event(2, "cleaning.finished", {"room": 205})
    mock_session.add_event(3, "cleaning.finished", {"room": 303})
    sched.run_cycle()

    notice = sched.notices.notices["N1"]
    assert notice.verified_before_deadline is True

    # New double arrival during inspection period must NOT be assigned to 303!
    for r_num, r_data in mock_session.rooms.items():
        if r_data["type"] == "double" and r_num != 303:
            r_data["occupied_by"] = "Busy"
    mock_session.add_booking(booking_id="B_NEW_DBL", guest="InspectorTest", room_type="double", status="arrived")
    sched.reconcile_state()
    sched.run_cycle()

    assert mock_session.bookings["B_NEW_DBL"]["room"] != 303


def test_insufficient_room_availability_escalates_without_invalid_assign(test_config, mock_session):
    """When all alternative family rooms are occupied, do not make an invalid smaller assignment."""
    for r_num, room in mock_session.rooms.items():
        if room["type"] == "family" and r_num != 205:
            room["occupied_by"] = "OtherFamily"
    mock_session.add_booking(booking_id="B_STUCK", guest="LargeFamily", room_type="family", room=205, status="checked_in")
    mock_session.rooms[205]["occupied_by"] = "LargeFamily"

    mock_session.add_event(
        1,
        "notice",
        {"notice_id": "N_FULL", "text": "Room 205 must be empty and clean by 17:08 for 1 hour."},
    )

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    # Must NOT move family into a single or double room; must escalate
    assert mock_session.bookings["B_STUCK"]["room"] == 205
    assert sched.notices.notices["N_FULL"].escalated_insufficient_rooms is True
    assert sched.notices.escalations_triggered == 1
    assert not any(path == "/assign" for path, _ in mock_session.post_calls)


def test_api_failures_reconnection_and_uncertain_post_reconciliation(test_config, mock_session):
    """GET retries on 500/429/timeout; uncertain POST reconciles state before any retry."""
    # Inject transient GET timeout and 429 on startup
    mock_session.next_get_errors = [
        requests.Timeout("timed out"),
        MockResponse(429, {"error": "rate limit"}, headers={"Retry-After": "0.1"}),
    ]

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()  # Succeeds via retries!
    assert sched.api.health.connected is True
    assert sched.api.health.rate_limit_hits == 1

    # Case A: Server applied /assign internally, then returned 500 -> reconciliation must prevent duplicate POST!
    mock_session.add_booking(booking_id="B_REC_OK", guest="Rita", room_type="single", status="arrived")
    sched.reconcile_state()

    def _apply_then_500():
        mock_session.bookings["B_REC_OK"]["room"] = 201
        mock_session.rooms[201]["occupied_by"] = "Rita"
        return MockResponse(500, {"error": "response lost after commit"})

    # Simulate commit-then-500 on next POST
    orig_post = mock_session.post

    def _patched_post(url, json=None, **kwargs):
        if url.endswith("/assign") and json and json.get("booking_id") == "B_REC_OK":
            mock_session.post_calls.append(("/assign", json))
            return _apply_then_500()
        return orig_post(url, json=json, **kwargs)

    mock_session.post = _patched_post  # type: ignore[method-assign]
    sched.run_cycle()
    mock_session.post = orig_post  # type: ignore[method-assign]

    rec_ok_attempts = [body for path, body in mock_session.post_calls if path == "/assign" and body["booking_id"] == "B_REC_OK"]
    assert len(rec_ok_attempts) == 1  # Reconcile saw room=201, so NO duplicate POST!
    assert sched.decision_engine.uncertain_post_events == 1

    # Case B: Server failed before applying /assign -> reconcile confirms room=None, then safely retries!
    mock_session.add_booking(booking_id="B_REC_RETRY", guest="Sam2", room_type="single", status="arrived")
    sched.reconcile_state()
    mock_session.next_post_errors = [MockResponse(500, {"error": "upstream hiccup"})]

    sched.run_cycle()
    rec_retry_attempts = [body for path, body in mock_session.post_calls if path == "/assign" and body["booking_id"] == "B_REC_RETRY"]
    assert len(rec_retry_attempts) == 2
    assert mock_session.bookings["B_REC_RETRY"]["room"] is not None


def test_scheduler_reconnects_after_transient_api_disconnect(test_config, mock_session, monkeypatch):
    """Scheduler recovers automatically when API temporarily disconnects during run_forever."""
    monkeypatch.setattr("scheduler.time.sleep", lambda _: None)
    sched = _make_scheduler(test_config, mock_session)

    # First run_cycle hits a GET timeout on /events after startup_sync succeeds; second cycle succeeds
    mock_session.next_get_errors = [
        MockResponse(200, {"hotel_time": mock_session.iso_now(), "day_finished": False}),  # /status
        MockResponse(200, {"hotel_time": mock_session.iso_now(), "rooms": list(mock_session.rooms.values())}),  # /rooms
        MockResponse(200, {"hotel_time": mock_session.iso_now(), "bookings": []}),  # /bookings
        MockResponse(200, {"hotel_time": mock_session.iso_now(), "events": [], "has_more": False}),  # startup /events
        # Cycle 1 /events fails all GET retries (3 attempts -> max_get_retries=2)
        requests.ConnectionError("drop 1"),
        requests.ConnectionError("drop 2"),
        requests.ConnectionError("drop 3"),
    ]
    sched.run_forever(use_tui=False, max_cycles=1)
    assert sched.api.health.connected is True


def test_rate_limiter_enforces_under_5_rps():
    """SlidingWindowRateLimiter enforces <= 5 calls in any 1.0s interval."""
    limiter = SlidingWindowRateLimiter(max_rps=4.5)
    timestamps: list[float] = []
    for _ in range(7):
        limiter.acquire()
        timestamps.append(time.monotonic())

    # First 5 happen immediately; 6th must wait past window so 6 calls never fall inside 1.0s
    assert (timestamps[5] - timestamps[0]) >= 1.0


def test_fire_door_above_that_floor_restricts_floor4_and_relocates(test_config, mock_session):
    """'The fire door on floor 3 is stuck. Until it is fixed tomorrow, nobody can stay above that floor.' restricts floor 4 only."""
    # Occupy guests on floor 3 (must NOT be moved) and floor 4 (MUST be relocated to floors 1-3)
    mock_session.add_booking(booking_id="B_F3", guest="FloorThreeGuest", room_type="single", room=301, status="in_house")
    mock_session.rooms[301]["occupied_by"] = "B_F3"

    mock_session.add_booking(booking_id="B_401", guest="Guest401", room_type="single", room=401, status="in_house")
    mock_session.rooms[401]["occupied_by"] = "B_401"
    mock_session.add_booking(booking_id="B_403", guest="Guest403", room_type="double", room=403, status="in_house")
    mock_session.rooms[403]["occupied_by"] = "B_403"
    mock_session.add_booking(booking_id="B_405", guest="Guest405", room_type="family", room=405, status="in_house")
    mock_session.rooms[405]["occupied_by"] = "B_405"

    # Prior events establish cursor=12 before the notice at event 13
    mock_session.add_event(
        12,
        "message.received",
        {"message_id": "M_KEEP", "booking_id": "B_F3", "text": "Everything is great."},
    )
    # Include a stale rooms=[301,302,303,304,305] list to ensure raw_text overrides stale pre-parsed list!
    mock_session.add_event(
        13,
        "notice",
        {
            "notice_id": "N_FIRE_DOOR",
            "rooms": [301, 302, 303, 304, 305],
            "text": "The fire door on floor 3 is stuck. Until it is fixed tomorrow, nobody can stay above that floor.",
        },
    )

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    notice = sched.notices.notices["N_FIRE_DOOR"]
    assert notice.affected_rooms == {401, 402, 403, 404, 405}
    assert notice.must_be_repaired is False
    assert notice.verified_before_deadline is True

    # Cursor and active session state preserved
    assert sched.events.last_event_id == 13
    assert "M_KEEP" in sched.messages.messages

    # Floor-3 guest was NOT moved unnecessarily
    assert mock_session.bookings["B_F3"]["room"] == 301

    # All 3 occupied floor-4 guests were relocated to floors 1-3
    for bid in ("B_401", "B_403", "B_405"):
        new_r = mock_session.bookings[bid]["room"]
        assert new_r is not None
        assert (new_r // 100) in (1, 2, 3)

    # All 5 floor-4 rooms are verified empty
    for r4 in (401, 402, 403, 404, 405):
        assert mock_session.rooms[r4]["occupied_by"] is None
        assert not sched.bookings.find_by_room(r4)

    # New high-floor arrival must be blocked from floor 4 and placed on floor 3
    mock_session.add_booking(
        booking_id="B_NEW_HIGH",
        guest="HighPref",
        room_type="double",
        comment="Please give us an upper floor.",
        status="arrived",
    )
    sched.reconcile_state()
    sched.run_cycle()
    new_high_room = mock_session.bookings["B_NEW_HIGH"]["room"]
    assert new_high_room is not None
    assert (new_high_room // 100) == 3


def test_relative_floor_notice_variants(test_config, mock_session):
    """General relative-floor parser handles 'below floor 2', 'above the 2nd floor', and 'floor 3 and above'."""
    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()

    n_below = sched.notices.parse_notice_text(
        "NB", "Water leak in lobby; no guests allowed below floor 2 until 18:00.", mock_session.now
    )
    assert n_below.affected_rooms == {101, 102, 103, 104, 105}

    n_above_2 = sched.notices.parse_notice_text(
        "NA2", "Elevator out; nobody can stay above the 2nd floor.", mock_session.now
    )
    assert n_above_2.affected_rooms == {301, 302, 303, 304, 305, 401, 402, 403, 404, 405}

    n_inc = sched.notices.parse_notice_text(
        "NI", "Fumigation on floor 3 and above until tomorrow.", mock_session.now
    )
    assert n_inc.affected_rooms == {301, 302, 303, 304, 305, 401, 402, 403, 404, 405}
