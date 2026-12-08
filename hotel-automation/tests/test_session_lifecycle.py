"""Tests for session completion (finished=true, HTTP 410) and new-session cursor resets."""

from __future__ import annotations

import json

from api_client import HotelApiClient, SessionFinishedError
from scheduler import HotelScheduler
from tests.conftest import MockResponse
from time_utils import HotelClock


def _make_scheduler(test_config, mock_session) -> HotelScheduler:
    clock = HotelClock(mock_session.now)
    api = HotelApiClient(test_config, clock, session=mock_session, sleep_fn=lambda _: None)
    return HotelScheduler(test_config, api_client=api, clock=clock)


def test_startup_stops_gracefully_when_finished_true_without_polling_events(test_config, mock_session):
    """When GET /status returns finished=true on startup, never poll /events and save final report."""
    mock_session.day_finished = True
    mock_session.add_event(84, "message.received", {"message_id": "M_OLD", "text": "Old"})

    sched = _make_scheduler(test_config, mock_session)
    sched.run_forever(use_tui=False)

    get_paths = [path for path, _ in mock_session.get_calls]
    assert "/status" in get_paths
    assert "/events" not in get_paths
    assert sched.events.last_event_id == 0
    assert (test_config.log_dir / "performance_report.json").is_file()


def test_stops_gracefully_when_finished_becomes_true_before_next_event_poll(test_config, mock_session, monkeypatch):
    """Polling stops immediately on finished=true without sending another GET /events."""
    monkeypatch.setattr("scheduler.time.sleep", lambda _: None)
    mock_session.add_event(1, "message.received", {"message_id": "M1", "text": "What time is breakfast?"})

    orig_get = mock_session.get
    status_calls = {"count": 0}

    def _get(url, params=None, **kwargs):
        path = "/" + url.split("/api/hotel/v1/")[-1]
        if path == "/status":
            status_calls["count"] += 1
            if status_calls["count"] >= 3:
                mock_session.day_finished = True
                return MockResponse(200, {"hotel_time": "22:00", "finished": True})
            return MockResponse(200, {"hotel_time": "21:55", "finished": False})
        return orig_get(url, params=params, **kwargs)

    mock_session.get = _get  # type: ignore[method-assign]
    sched = _make_scheduler(test_config, mock_session)
    sched.run_forever(use_tui=False)

    event_calls = [params for path, params in mock_session.get_calls if path == "/events"]
    # Startup + Cycle 1 only; Cycle 2 sees finished=true on /status and skips /events!
    assert len(event_calls) == 2
    assert (test_config.log_dir / "performance_report.json").is_file()
    assert (test_config.log_dir / "audit_events.jsonl").is_file()


def test_http_410_handled_as_finished_session_without_retries(test_config, mock_session, monkeypatch):
    """HTTP 410 on GET /events stops immediately without retryable-error backoff."""
    monkeypatch.setattr("scheduler.time.sleep", lambda _: None)
    orig_get = mock_session.get

    def _get_with_410(url, params=None, **kwargs):
        path = "/" + url.split("/api/hotel/v1/")[-1]
        if path == "/events":
            mock_session.get_calls.append(("/events", params or {}))
            return MockResponse(410, {"error": "Hotel day finished", "hotel_time": "22:00"})
        return orig_get(url, params=params, **kwargs)

    mock_session.get = _get_with_410  # type: ignore[method-assign]
    sched = _make_scheduler(test_config, mock_session)
    sched.run_forever(use_tui=False)

    # Must NOT retry HTTP 410 (only 1 /events request before graceful exit!)
    event_calls = [path for path, _ in mock_session.get_calls if path == "/events"]
    assert len(event_calls) == 1
    assert (test_config.log_dir / "performance_report.json").is_file()


def test_api_client_raises_session_finished_on_410_without_retry(test_config, mock_session):
    """HotelApiClient raises SessionFinishedError immediately on HTTP 410."""
    mock_session.next_get_errors = [MockResponse(410, {"error": "Gone"})]
    clock = HotelClock(mock_session.now)
    api = HotelApiClient(test_config, clock, session=mock_session, sleep_fn=lambda _: None)

    try:
        api.get_events(after=84)
        assert False, "Expected SessionFinishedError"
    except SessionFinishedError as exc:
        assert exc.status_code == 410
        assert len(mock_session.get_calls) == 1  # No retries!


def test_new_practice_session_resets_cursor_to_zero_and_clears_stale_state(test_config, mock_session, monkeypatch):
    """Starting a new practice session resets cursor from #84 to 0 and discards stale session state."""
    monkeypatch.setattr("scheduler.time.sleep", lambda _: None)
    sched = _make_scheduler(test_config, mock_session)

    # --- Session 1: reaches cursor 84 and finishes ---
    mock_session.add_booking(booking_id="B_OLD", guest="OldGuest", room_type="single", status="arrived")
    mock_session.add_event(
        84,
        "message.received",
        {"message_id": "M_OLD", "booking_id": "B_OLD", "text": "Hello from session 1"},
        occurred_at="2026-04-12T21:50:00Z",
    )

    orig_get = mock_session.get
    phase = {"session": 1, "cycle": 0}

    def _multi_session_get(url, params=None, **kwargs):
        path = "/" + url.split("/api/hotel/v1/")[-1]
        if path == "/status":
            if phase["session"] == 1:
                phase["cycle"] += 1
                if phase["cycle"] >= 3:
                    return MockResponse(200, {"hotel_time": "22:00", "finished": True})
                return MockResponse(200, {"hotel_time": "21:55", "finished": False})
            else:
                phase["cycle"] += 1
                if phase["cycle"] >= 3:
                    return MockResponse(200, {"hotel_time": "22:00", "finished": True})
                return MockResponse(200, {"hotel_time": "06:10", "finished": False})
        return orig_get(url, params=params, **kwargs)

    mock_session.get = _multi_session_get  # type: ignore[method-assign]
    sched.run_forever(use_tui=False)

    assert sched.events.last_event_id == 84
    assert "B_OLD" in sched.bookings.bookings
    assert "M_OLD" in sched.messages.messages
    audit_path = test_config.log_dir / "audit_events.jsonl"
    audit_lines_s1 = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(audit_lines_s1) >= 1

    # --- Session 2: brand new practice session starts at 06:10 with event seq=1 ---
    phase["session"] = 2
    phase["cycle"] = 0
    mock_session.get_calls.clear()
    mock_session.post_calls.clear()
    mock_session.bookings.clear()
    mock_session.events.clear()
    mock_session.add_booking(booking_id="B_NEW", guest="NewGuest", room_type="double", status="arrived")
    mock_session.add_event(
        1,
        "message.received",
        {"message_id": "M_NEW", "booking_id": "B_NEW", "text": "What time is check-out?"},
        occurred_at="2026-04-12T06:10:00Z",
    )

    sched.run_forever(use_tui=False)

    # First /events call in Session 2 MUST use after=0 (NOT after=84!)
    s2_event_calls = [params for path, params in mock_session.get_calls if path == "/events"]
    assert s2_event_calls[0]["after"] == 0
    assert sched.events.last_event_id == 1

    # Stale bookings/messages from Session 1 must be gone; Session 2 actions succeeded
    assert "B_OLD" not in sched.bookings.bookings
    assert "M_OLD" not in sched.messages.messages
    assert "B_NEW" in sched.bookings.bookings
    assert "M_NEW" in sched.messages.messages
    assert sched.messages.messages["M_NEW"].replied is True

    # Logs were preserved (appended across sessions) and final report updated
    audit_lines_s2 = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(audit_lines_s2) > len(audit_lines_s1)
    report = json.loads((test_config.log_dir / "performance_report.json").read_text(encoding="utf-8"))
    assert report["categories"]["messages_and_repairs_20"]["messages_replied"] == 1
