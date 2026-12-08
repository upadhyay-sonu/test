"""Shared fixtures and stateful mock Azzurro Hotels API server for pytest."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from typing import Any, Optional

import pytest
import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import HotelConfig
from room_manager import infer_room_type_from_number


class MockResponse:
    """Minimal requests.Response stand-in."""

    def __init__(self, status_code: int, json_data: Any = None, text: str = "", headers: Optional[dict[str, str]] = None) -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text or ("" if json_data is None else str(json_data))
        self.content = b"" if json_data is None and not text else b"1"
        self.headers = headers or {}
        self.url = "https://mock.azzurrohotels.com/api/hotel/v1"

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("No JSON")
        return self._json


class MockHotelSession:
    """Stateful fake requests.Session simulating the 20-room Azzurro Hotels API."""

    def __init__(self, start_time: Optional[datetime] = None) -> None:
        self.headers: dict[str, str] = {}
        self.now = start_time or datetime(2026, 4, 12, 14, 0, 0, tzinfo=timezone.utc)
        self.day_finished = False

        self.rooms: dict[int, dict[str, Any]] = {}
        for floor in (1, 2, 3, 4):
            for idx in (1, 2, 3, 4, 5):
                r = floor * 100 + idx
                self.rooms[r] = {
                    "room": r,
                    "floor": floor,
                    "type": infer_room_type_from_number(r),
                    "occupied_by": None,
                    "clean": True,
                    "cleaner_inside": False,
                }

        self.bookings: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.post_calls: list[tuple[str, dict[str, Any]]] = []
        self.get_calls: list[tuple[str, dict[str, Any]]] = []

        # Fault-injection hooks
        self.next_get_errors: list[Any] = []
        self.next_post_errors: list[Any] = []
        self.page_size: int = 50

    def iso_now(self) -> str:
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def advance_minutes(self, minutes: int) -> None:
        self.now += timedelta(minutes=minutes)

    def add_booking(self, **kwargs: Any) -> dict[str, Any]:
        b = {
            "booking_id": kwargs["booking_id"],
            "guest": kwargs.get("guest", "Alice"),
            "room_type": kwargs.get("room_type", "single"),
            "children": kwargs.get("children", 0),
            "step_free": kwargs.get("step_free", False),
            "nights": kwargs.get("nights", 1),
            "status": kwargs.get("status", "confirmed"),
            "room": kwargs.get("room"),
            "comment": kwargs.get("comment", ""),
            "arrival_time": kwargs.get("arrival_time", self.iso_now()),
            "checkout_due": kwargs.get("checkout_due"),
        }
        self.bookings[b["booking_id"]] = b
        return b

    def add_event(self, event_id: int, event_type: str, data: dict[str, Any], occurred_at: Optional[str] = None) -> dict[str, Any]:
        ev = {
            "event_id": event_id,
            "type": event_type,
            "occurred_at": occurred_at or self.iso_now(),
            "data": data,
        }
        self.events.append(ev)
        return ev

    def get(self, url: str, params: Optional[dict[str, Any]] = None, **kwargs: Any) -> MockResponse:
        path = "/" + url.split("/api/hotel/v1/")[-1]
        self.get_calls.append((path, params or {}))

        if self.next_get_errors:
            err = self.next_get_errors.pop(0)
            if isinstance(err, Exception):
                raise err
            return err

        if path == "/status":
            return MockResponse(200, {"hotel_time": self.iso_now(), "day_finished": self.day_finished, "status": "finished" if self.day_finished else "running"})

        if path == "/rooms":
            return MockResponse(200, {"hotel_time": self.iso_now(), "rooms": list(self.rooms.values())})

        if path == "/bookings":
            return MockResponse(200, {"hotel_time": self.iso_now(), "bookings": list(self.bookings.values())})

        if path == "/events":
            after = int((params or {}).get("after", 0))
            filtered = [e for e in self.events if int(e["event_id"]) > after]
            filtered.sort(key=lambda e: int(e["event_id"]))
            batch = filtered[: self.page_size]
            has_more = len(filtered) > len(batch)
            return MockResponse(200, {"hotel_time": self.iso_now(), "events": batch, "has_more": has_more})

        return MockResponse(404, {"error": f"Unknown path {path}"})

    def post(self, url: str, json: Optional[dict[str, Any]] = None, **kwargs: Any) -> MockResponse:
        path = "/" + url.split("/api/hotel/v1/")[-1]
        body = json or {}
        self.post_calls.append((path, body))

        if self.next_post_errors:
            err = self.next_post_errors.pop(0)
            if isinstance(err, Exception):
                raise err
            return err

        if path == "/assign":
            bid = body.get("booking_id")
            room_num = body.get("room")
            if not bid or not isinstance(room_num, int):
                return MockResponse(400, {"error": "Invalid /assign schema"})
            if room_num not in self.rooms:
                return MockResponse(404, {"error": "Room not found"})
            room = self.rooms[room_num]
            booking = self.bookings.get(bid)
            if booking is None:
                return MockResponse(404, {"error": "Booking not found"})
            if not room["clean"]:
                return MockResponse(400, {"error": "Cannot assign dirty room"})
            if room["occupied_by"] is not None:
                return MockResponse(400, {"error": "Room already occupied"})

            # Vacate old room if relocating
            old_room = booking.get("room")
            if old_room and old_room in self.rooms:
                self.rooms[old_room]["occupied_by"] = None
                self.rooms[old_room]["clean"] = False

            booking["room"] = room_num
            room["occupied_by"] = booking["guest"]
            return MockResponse(200, {"hotel_time": self.iso_now(), "ok": True})

        if path == "/clean":
            room_num = body.get("room")
            if not isinstance(room_num, int) or room_num not in self.rooms:
                return MockResponse(400, {"error": "Invalid /clean schema"})
            room = self.rooms[room_num]
            if room["occupied_by"] is not None:
                return MockResponse(400, {"error": "Cannot clean occupied room"})
            room["cleaner_inside"] = True
            return MockResponse(200, {"hotel_time": self.iso_now(), "ok": True})

        if path == "/repair":
            room_num = body.get("room")
            if not isinstance(room_num, int) or room_num not in self.rooms:
                return MockResponse(400, {"error": "Invalid /repair schema"})
            return MockResponse(200, {"hotel_time": self.iso_now(), "ok": True})

        if path == "/reply":
            required = {"message_id", "text", "topics", "escalate"}
            if not required.issubset(body.keys()):
                return MockResponse(400, {"error": "Invalid /reply schema"})
            return MockResponse(200, {"hotel_time": self.iso_now(), "ok": True})

        return MockResponse(404, {"error": f"Unknown path {path}"})


@pytest.fixture
def test_config(tmp_path: Path) -> HotelConfig:
    return HotelConfig(
        api_base_url="https://mock.azzurrohotels.com/api/hotel/v1",
        api_key="test-key",
        rate_limit_rps=5.0,
        request_timeout_sec=2.0,
        max_get_retries=2,
        poll_interval_sec=0.05,
        reconcile_interval_sec=60.0,
        assign_lookahead_minutes=15,
        log_dir=tmp_path / "logs",
    )


@pytest.fixture
def mock_session() -> MockHotelSession:
    return MockHotelSession()
