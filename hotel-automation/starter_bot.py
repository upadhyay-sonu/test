"""Standalone single-file hotel automation bot (reference/starter script)."""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

from dotenv import load_dotenv
import requests

load_dotenv()

# =====================================
# HOTEL AUTOMATION BOT
# =====================================

BASE_URL = os.getenv(
    "HOTEL_API_BASE_URL",
    "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1",
)

# Reads HOTEL_API_KEY from .env / environment; fallback placeholder below.
API_KEY = os.getenv("HOTEL_API_KEY", "").strip() or "PASTE_YOUR_API_KEY_HERE"

HEADERS = {
    "Authorization": "Bearer " + API_KEY,
    "Content-Type": "application/json",
}

STATE_FILE = "hotel_state.json"
last_request = 0
state = {}


class SessionFinishedError(RuntimeError):
    """Raised on HTTP 410 when the hotel session has finished."""


def new_state():
    return {
        "cursor": 0,
        "last_hotel_time": None,
        "finished": False,
        "bookings": {},
        "arrivals": [],
        "cancelled": [],
        "assigned": [],
        "clean_queue": {},
        "repair_queue": {},
        "replied": {},
        "notices": [],
    }


def save_state():
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def api(method, path, data=None):
    global last_request

    # Respect the API limit of 5 requests per second.
    wait = 0.25 - (time.monotonic() - last_request)
    if wait > 0:
        time.sleep(wait)

    response = requests.request(
        method,
        BASE_URL + path,
        headers=HEADERS,
        json=data,
        timeout=20,
    )

    last_request = time.monotonic()

    try:
        result = response.json()
    except ValueError:
        result = {"response": response.text}

    if response.status_code == 410:
        raise SessionFinishedError("HTTP 410: {}".format(result))

    if not response.ok:
        raise RuntimeError(
            "HTTP {}: {}".format(response.status_code, result)
        )

    return result


def get(path):
    return api("GET", path)


def post(path, data):
    return api("POST", path, data)


# =====================================
# BOOKING DATA
# =====================================


def refresh_bookings():
    first = get("/bookings")
    all_bookings = first.get("bookings", [])

    pages = first.get("pages", 1)

    for page in range(2, pages + 1):
        result = get("/bookings?page={}".format(page))
        all_bookings.extend(result.get("bookings", []))

    for booking in all_bookings:
        bid = booking.get("booking_id")
        if bid:
            state["bookings"][bid] = booking

    save_state()


def refresh_rooms():
    return get("/rooms").get("rooms", [])


# =====================================
# ROOM ALLOCATION
# =====================================

ROOM_RANK = {
    "single": 1,
    "double": 2,
    "family": 3,
}


def room_rank(room):
    number = int(room["room"]) % 10

    if number in (1, 2):
        return 1
    if number in (3, 4):
        return 2
    return 3


def suitable_room(booking, rooms):
    required = ROOM_RANK.get(
        booking.get("room_type"), 1
    )

    comment = (
        booking.get("comment") or ""
    ).lower()

    step_free = booking.get("step_free", False)

    candidates = []

    for room in rooms:
        if room.get("occupied_by") is not None:
            continue

        if not room.get("clean"):
            continue

        if room.get("cleaner_inside"):
            continue

        floor = room["floor"]
        rank = room_rank(room)

        if rank < required:
            continue

        if step_free and floor != 1:
            continue

        # Respect explicit floor preferences.
        if "ground floor" in comment or "floor 1" in comment:
            if floor != 1:
                continue

        if "upper floor" in comment or "high floor" in comment:
            if floor < 3:
                continue

        candidates.append(room)

    if not candidates:
        return None

    # Use the smallest suitable room first.
    candidates.sort(
        key=lambda r: (
            room_rank(r),
            r["floor"],
            r["room"],
        )
    )

    return candidates[0]["room"]


def allocate_arrivals(rooms):
    for bid in list(state["arrivals"]):

        if bid in state["cancelled"]:
            state["arrivals"].remove(bid)
            continue

        if bid in state["assigned"]:
            state["arrivals"].remove(bid)
            continue

        booking = state["bookings"].get(bid)

        if not booking:
            continue

        room = suitable_room(booking, rooms)

        if room is None:
            print("WAITING FOR SUITABLE ROOM:", bid)
            continue

        try:
            post("/assign", {
                "booking_id": bid,
                "room": room,
            })

            print("ROOM ASSIGNED:", bid, "->", room)

            state["assigned"].append(bid)
            state["arrivals"].remove(bid)
            save_state()

            # Refresh after changing room occupancy.
            rooms = refresh_rooms()

        except Exception as e:
            print("ASSIGNMENT RETRY:", bid, e)

    return rooms


# =====================================
# CLEANING MANAGEMENT
# =====================================


def add_dirty_room(room):
    room = str(room)

    if room not in state["clean_queue"]:
        state["clean_queue"][room] = {
            "requested": False,
        }

    save_state()


def clean_rooms(rooms):
    room_map = {
        str(r["room"]): r for r in rooms
    }

    for room_number, job in list(
        state["clean_queue"].items()
    ):
        if job.get("requested"):
            continue

        room = room_map.get(room_number)

        if not room:
            continue

        if room.get("occupied_by") is not None:
            continue

        if room.get("clean"):
            state["clean_queue"].pop(room_number)
            save_state()
            continue

        if room.get("cleaner_inside"):
            continue

        try:
            post("/clean", {
                "room": int(room_number),
            })

            job["requested"] = True
            print("CLEANING STARTED:", room_number)
            save_state()

        except Exception as e:
            print("CLEANING WILL RETRY:", room_number, e)


# =====================================
# MESSAGE CLASSIFICATION
# =====================================


def classify_message(message):
    text = message.lower()
    topics = []

    safety_words = [
        "burning", "smoke", "fire", "socket",
        "electric shock", "gas leak", "hurt",
        "injury", "unsafe", "danger", "bleeding",
    ]

    refund_words = [
        "refund", "money back", "give my money",
        "reimburse",
    ]

    repair_words = [
        "broken", "not working", "stopped working",
        "leaking", "blocked", "damaged",
        "air conditioning", "ac ", "socket",
    ]

    safety = any(word in text for word in safety_words)
    refund = any(word in text for word in refund_words)
    repair = any(word in text for word in repair_words)

    if safety:
        topics.extend(["safety", "room_problem"])
    elif repair:
        topics.append("room_problem")

    if refund:
        topics.append("refund")

    if "noise" in text or "loud" in text:
        topics.append("noise")

    if "late" in text or "delayed" in text:
        topics.append("late_arrival")

    if "early check" in text or "early arrival" in text:
        topics.append("early_checkin")

    if "lost" in text or "missing item" in text:
        topics.append("lost_property")

    if not topics:
        topics.append("question")

    return topics, safety, refund, repair


def find_guest_room(bid, rooms):
    for room in rooms:
        if room.get("occupied_by") == bid:
            return room["room"]

    booking = state["bookings"].get(bid, {})
    return booking.get("room")


def handle_message(data, rooms):
    message_id = data.get("message_id")
    bid = data.get("booking_id")
    text = data.get("text", "")

    if not message_id:
        return

    if message_id in state["replied"]:
        return

    topics, safety, refund, repair = classify_message(text)

    room_number = find_guest_room(bid, rooms)

    if safety:
        reply = (
            "Please move away from the affected area and "
            "do not touch the equipment. I am escalating "
            "this safety concern to the manager and arranging "
            "urgent assistance. Please contact reception now."
        )

    elif refund:
        reply = (
            "I'm sorry for the inconvenience. I cannot "
            "promise or approve a refund. I have escalated "
            "your request to the manager for review."
        )

    elif repair:
        reply = (
            "I'm sorry about this room problem. I have "
            "requested assistance from our maintenance team. "
            "Please contact reception if the problem becomes urgent."
        )

    elif "late_arrival" in topics:
        reply = (
            "Thank you for letting us know. Please contact "
            "reception to confirm late check-in arrangements. "
            "I cannot guarantee an arrangement until reception confirms it."
        )

    elif "early_checkin" in topics:
        reply = (
            "Thank you for your message. Early check-in "
            "depends on room availability. Please confirm "
            "with reception before arriving."
        )

    elif "noise" in topics:
        reply = (
            "I'm sorry about the disturbance. I will notify "
            "the hotel team so they can look into it."
        )

    elif "lost_property" in topics:
        reply = (
            "I'm sorry to hear that. Please tell reception "
            "what item is missing and where you last saw it "
            "so the team can investigate."
        )

    else:
        reply = (
            "Thank you for your message. I will check this "
            "with reception and provide confirmed information."
        )

    # Record the attempt before sending to avoid duplicate replies.
    state["replied"][message_id] = True
    save_state()

    try:
        post("/reply", {
            "message_id": message_id,
            "text": reply,
            "topics": topics,
            "escalate": bool(safety or refund),
        })

        print("MESSAGE ANSWERED:", message_id)

    except Exception as e:
        print("MESSAGE RESULT NEEDS CHECK:", message_id, e)

    if repair and room_number is not None:
        key = str(room_number)

        if key not in state["repair_queue"]:
            state["repair_queue"][key] = {
                "requested": False,
            }
            save_state()


# =====================================
# REPAIR MANAGEMENT
# =====================================


def repair_rooms():
    for room_number, job in list(
        state["repair_queue"].items()
    ):
        if job.get("requested"):
            continue

        try:
            post("/repair", {
                "room": int(room_number),
            })

            job["requested"] = True
            print("REPAIR STARTED:", room_number)
            save_state()

        except Exception as e:
            print("REPAIR WILL RETRY:", room_number, e)


# =====================================
# EVENT PROCESSING
# =====================================


def process_event(event, rooms):
    event_type = event.get("type")
    data = event.get("data", {})

    if event_type == "booking.created":
        bid = data.get("booking_id")
        if bid:
            state["bookings"][bid] = data

    elif event_type == "booking.changed":
        bid = data.get("booking_id")
        if bid in state["bookings"]:
            state["bookings"][bid].update(data)

    elif event_type == "booking.cancelled":
        bid = data.get("booking_id")
        if bid:
            if bid not in state["cancelled"]:
                state["cancelled"].append(bid)
            if bid in state["arrivals"]:
                state["arrivals"].remove(bid)
            print("BOOKING CANCELLED:", bid)

    elif event_type == "guest.arrived":
        bid = data.get("booking_id")
        if bid and bid not in state["assigned"]:
            if bid not in state["arrivals"]:
                state["arrivals"].append(bid)
            print("GUEST ARRIVED:", bid)

    elif event_type == "guest.checked_out":
        room = data.get("room")
        if room is not None:
            add_dirty_room(room)
            print("CHECKOUT:", room, "needs cleaning")

    elif event_type == "message.received":
        handle_message(data, rooms)

    elif event_type == "cleaning.finished":
        room = str(data.get("room"))
        state["clean_queue"].pop(room, None)
        print("CLEANING FINISHED:", room)

    elif event_type == "repair.finished":
        room = str(data.get("room"))
        state["repair_queue"].pop(room, None)
        print("REPAIR FINISHED:", room)

    elif event_type == "notice":
        notice_id = event.get("event_id")

        if notice_id not in state["notices"]:
            state["notices"].append(notice_id)

            print("\n" + "!" * 60)
            print("MANAGER ATTENTION REQUIRED")
            print(json.dumps(data, indent=2))
            print("Read this notice and act before its deadline.")
            print("!" * 60 + "\n")

    save_state()


# =====================================
# MAIN HOTEL LOOP
# =====================================


def run_hotel():
    global state
    print("\nHOTEL AUTOMATION STARTED")

    # Check GET /status BEFORE starting event polling.
    try:
        status = get("/status")
    except SessionFinishedError:
        print("\nHOTEL DAY FINISHED (HTTP 410) before startup.")
        state["finished"] = True
        save_state()
        return

    if status.get("finished"):
        print("\nHOTEL DAY ALREADY FINISHED!")
        print("Final status:", status)
        state["finished"] = True
        save_state()
        return

    current_time = status.get("hotel_time")
    prev_time = state.get("last_hotel_time")
    if state.get("finished") or (prev_time and current_time and current_time < prev_time):
        print("New practice session detected; resetting cursor to 0 and clearing stale state.")
        state = new_state()
        save_state()

    state["last_hotel_time"] = current_time
    refresh_bookings()

    rooms = refresh_rooms()

    # Clean any already-vacant dirty rooms.
    for room in rooms:
        if (
            room.get("occupied_by") is None
            and not room.get("clean")
            and not room.get("cleaner_inside")
        ):
            add_dirty_room(room["room"])

    print("Initial hotel information loaded.")

    last_booking_refresh = time.monotonic()

    while True:
        try:
            status = get("/status")
            state["last_hotel_time"] = status.get("hotel_time")

            print(
                "\nHotel time:",
                status.get("hotel_time"),
                "| Finished:",
                status.get("finished"),
            )

            if status.get("finished"):
                print("\nHOTEL DAY FINISHED!")
                print("Final status:", status)
                state["finished"] = True
                save_state()
                break

            # Read new events.
            result = get(
                "/events?after={}".format(state["cursor"])
            )

            events = result.get("events", [])

            for event in events:
                process_event(event, rooms)

            if "next" in result:
                state["cursor"] = max(
                    state["cursor"],
                    int(result["next"]),
                )
            elif events:
                state["cursor"] = max(
                    state["cursor"],
                    max(int(e.get("seq", 0)) for e in events),
                )

            save_state()

            # Refresh booking report periodically.
            if time.monotonic() - last_booking_refresh >= 30:
                refresh_bookings()
                last_booking_refresh = time.monotonic()

            rooms = refresh_rooms()

            # Automatically manage arriving guests.
            rooms = allocate_arrivals(rooms)

            # Schedule cleaning and repairs.
            clean_rooms(rooms)
            repair_rooms()

            time.sleep(3)

        except SessionFinishedError:
            print("\nHOTEL DAY FINISHED (HTTP 410). Stopping gracefully.")
            state["finished"] = True
            save_state()
            break

        except KeyboardInterrupt:
            print("\nBot stopped by user.")
            save_state()
            break

        except Exception as error:
            print("\nTEMPORARY ERROR:", error)
            print("Keeping saved state and retrying.")
            save_state()
            time.sleep(5)


# =====================================
# START
# =====================================

if __name__ == "__main__":

    if API_KEY == "PASTE_YOUR_API_KEY_HERE":
        print("Please add your API key first (in .env HOTEL_API_KEY or API_KEY).")
        sys.exit(1)

    if "--reset" in sys.argv:
        state = new_state()
        save_state()
        print("Saved state reset.")

    elif os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)

    else:
        state = new_state()
        save_state()

    run_hotel()
