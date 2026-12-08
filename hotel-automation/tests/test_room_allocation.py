"""Tests for room allocation constraints, step-free, scarcity, dirty prevention, and comments."""

from __future__ import annotations

from api_client import HotelApiClient
from scheduler import HotelScheduler
from time_utils import HotelClock


def _make_scheduler(test_config, mock_session) -> HotelScheduler:
    clock = HotelClock(mock_session.now)
    api = HotelApiClient(test_config, clock, session=mock_session, sleep_fn=lambda _: None)
    sched = HotelScheduler(test_config, api_client=api, clock=clock)
    return sched


def test_single_double_family_allocation_and_upgrade_rules(test_config, mock_session):
    """Guests receive exact or larger room types, never smaller, while conserving family rooms."""
    # Occupy all singles except 201 and 101; occupy all doubles except 303
    for r_num, room in mock_session.rooms.items():
        if room["type"] == "single" and r_num not in (101, 201):
            room["occupied_by"] = "Existing"
        if room["type"] == "double" and r_num != 303:
            room["occupied_by"] = "Existing"

    mock_session.add_booking(booking_id="B_SINGLE", guest="Sam", room_type="single", status="arrived")
    mock_session.add_booking(booking_id="B_DOUBLE", guest="Dana", room_type="double", status="arrived")
    mock_session.add_booking(booking_id="B_FAMILY", guest="Fay", room_type="family", status="arrived")

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    assert mock_session.bookings["B_SINGLE"]["room"] == 201  # Protects floor-1 101 for step_free!
    assert mock_session.bookings["B_DOUBLE"]["room"] == 303
    assert mock_session.bookings["B_FAMILY"]["room"] % 10 == 5

    # Another double arrives when all doubles are occupied -> upgrades to family, never single!
    mock_session.add_booking(booking_id="B_DOUBLE_UP", guest="Dan2", room_type="double", status="arrived")
    sched.reconcile_state()
    sched.run_cycle()
    assigned_up = mock_session.bookings["B_DOUBLE_UP"]["room"]
    assert assigned_up is not None
    assert assigned_up % 10 == 5


def test_never_assigns_smaller_room(test_config, mock_session):
    """A family booking must never be placed in a single or double room even if family rooms are full."""
    for r_num, room in mock_session.rooms.items():
        if room["type"] == "family":
            room["occupied_by"] = "OtherFamily"

    mock_session.add_booking(booking_id="B_FAM_WAIT", guest="NoSpace", room_type="family", status="arrived")

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    assert mock_session.bookings["B_FAM_WAIT"]["room"] is None
    assert not any(path == "/assign" for path, _ in mock_session.post_calls)


def test_step_free_flag_and_comment_allocation(test_config, mock_session):
    """Both step_free=True and wheelchair/no-stairs comments enforce floor 1."""
    mock_session.add_booking(booking_id="B_SF1", guest="WheelchairFlag", room_type="single", step_free=True, status="arrived")
    mock_session.add_booking(
        booking_id="B_SF2",
        guest="WheelchairComment",
        room_type="double",
        step_free=False,
        comment="Guest uses a wheelchair and cannot climb stairs",
        status="arrived",
    )

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    r1 = mock_session.bookings["B_SF1"]["room"]
    r2 = mock_session.bookings["B_SF2"]["room"]
    assert r1 in (101, 102)
    assert r2 in (103, 104)


def test_dirty_and_occupied_room_prevention(test_config, mock_session):
    """System must never assign dirty rooms or rooms with cleaner_inside or occupied_by."""
    # Make every single room dirty or occupied except 401
    for r_num, room in mock_session.rooms.items():
        if room["type"] == "single" and r_num != 401:
            room["clean"] = False
        if room["type"] in ("double", "family"):
            room["occupied_by"] = "Occupied"
    mock_session.rooms[401]["cleaner_inside"] = True

    mock_session.add_booking(booking_id="B_WAIT", guest="CleanOnly", room_type="single", status="arrived")

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    assert mock_session.bookings["B_WAIT"]["room"] is None
    assert not any(path == "/assign" for path, _ in mock_session.post_calls)


def test_real_practice_comment_preferences_and_upgrades(test_config, mock_session):
    """Comments for floor >=3, floor <=2, and bigger bed upgrade are honored accurately."""
    mock_session.add_booking(
        booking_id="B_HIGH",
        guest="Rosa",
        room_type="double",
        comment="Street noise keeps me awake, so please put us on floor 3 or higher.",
        status="arrived",
    )
    mock_session.add_booking(
        booking_id="B_LOW",
        guest="Elena",
        room_type="double",
        comment="I am scared of heights, nothing above the second floor please.",
        status="arrived",
    )
    mock_session.add_booking(
        booking_id="B_BIGGER",
        guest="Umar",
        room_type="single",
        comment="My sister is joining me now, so we need a bigger bed than I booked.",
        status="arrived",
    )

    sched = _make_scheduler(test_config, mock_session)
    sched.startup_sync()
    sched.run_cycle()

    high_room = mock_session.bookings["B_HIGH"]["room"]
    low_room = mock_session.bookings["B_LOW"]["room"]
    bigger_room = mock_session.bookings["B_BIGGER"]["room"]

    assert high_room // 100 >= 3
    assert low_room // 100 <= 2
    assert bigger_room % 10 in (3, 4, 5)  # Upgraded from single to double/family!
