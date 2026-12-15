"""Unit and property-based tests for homeops/constraints.py."""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from homeops.constraints import (
    Schedule,
    ScheduledBooking,
    ViolationCode,
    WorldState,
    check_area_not_served,
    check_daily_cap,
    check_duration_mismatch,
    check_outside_window,
    check_outside_working_hours,
    check_overlaps,
    check_skill_mismatches,
    check_travel_buffers,
    check_unknown_helpers,
    check_unknown_tasks,
    churn,
    continuity_rate,
    fairness,
    schedule_diff,
    validate_schedule,
)
from homeops.db import create_db_engine, create_session_factory, init_db
from homeops.models import (
    Area,
    AssignmentHistory,
    Booking,
    BookingStatus,
    Helper,
    Household,
    Skill,
    Task,
    TaskType,
    WorkingHours,
)
from homeops.seed import seed_world
from homeops.time_rules import IST

MONDAY = date(2026, 12, 14)


def _dt(hour: int, minute: int = 0, day_offset: int = 0) -> datetime:
    day = MONDAY + timedelta(days=day_offset)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


def _base_world() -> WorldState:
    mon_sat = {d: WorkingHours(start=time(8, 0), end=time(20, 0)) for d in range(6)}
    return WorldState(
        helpers=[
            Helper(
                id="H1",
                name="Priya S",
                skills={Skill.CLEANING, Skill.DEEP_CLEANING},
                areas={Area.HSR_LAYOUT},
                working_hours=mon_sat,
                daily_cap_minutes=360,
            ),
            Helper(
                id="H2",
                name="Priya K",
                skills={Skill.COOKING},
                areas={Area.KORAMANGALA},
                working_hours=mon_sat,
                daily_cap_minutes=360,
            ),
            Helper(
                id="H3",
                name="Anitha Rao",
                skills={Skill.CLEANING, Skill.COOKING},
                areas={Area.HSR_LAYOUT, Area.KORAMANGALA},
                working_hours=mon_sat,
                daily_cap_minutes=360,
            ),
        ],
        households=[
            Household(id="HH1", name="Sharma", area=Area.HSR_LAYOUT, address_label="HSR S2"),
            Household(id="HH2", name="Iyer", area=Area.HSR_LAYOUT, address_label="HSR S1"),
            Household(id="HH3", name="Reddy", area=Area.KORAMANGALA, address_label="KRM 4B"),
        ],
        history=[
            AssignmentHistory(household_id="HH1", helper_id="H1", times_served=5),
            AssignmentHistory(household_id="HH2", helper_id="H1", times_served=0),
            AssignmentHistory(household_id="HH3", helper_id="H2", times_served=3),
        ],
    )


def _make_entry(
    booking_id: str = "B1",
    task_id: str = "T1",
    helper_id: str = "H1",
    household_id: str = "HH1",
    start: datetime | None = None,
    end: datetime | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    duration_min: int = 60,
    task_type: TaskType = TaskType.CLEANING,
    skills: set[Skill] | None = None,
    status: BookingStatus = BookingStatus.PLANNED,
) -> ScheduledBooking:
    b_start = start or _dt(9, 0)
    b_end = end or (b_start + timedelta(minutes=duration_min))
    w_start = window_start or _dt(8, 0)
    w_end = window_end or _dt(12, 0)
    task = Task(
        id=task_id,
        household_id=household_id,
        type=task_type,
        duration_min=duration_min,
        required_skills=skills if skills is not None else {Skill.CLEANING},
        window_start=w_start,
        window_end=w_end,
        source_request_id="REQ1",
    )
    booking = Booking(
        id=booking_id,
        task_id=task_id,
        helper_id=helper_id,
        start=b_start,
        end=b_end,
        status=status,
    )
    return ScheduledBooking(booking=booking, task=task)


def test_seeded_world_passes_all_hard_constraints() -> None:
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        seeded = seed_world(session, week_start=MONDAY, seed=42)

    world = WorldState(
        helpers=seeded.helpers,
        households=seeded.households,
        history=seeded.history,
    )
    schedule = Schedule.from_bookings_and_tasks(seeded.bookings, seeded.tasks)
    assert validate_schedule(world, schedule) == []


def test_overlap_pass_touching_and_fail_including_nested_three_way() -> None:
    world = _base_world()

    # Touching end-to-start at the same home: no overlap and no buffer needed.
    touching = Schedule(
        entries=[
            _make_entry("B1", "T1", start=_dt(9, 0), end=_dt(10, 0)),
            _make_entry("B2", "T2", start=_dt(10, 0), end=_dt(11, 0)),
        ]
    )
    assert check_overlaps(world, touching) == []
    assert validate_schedule(world, touching) == []

    # Three bookings where A spans across both B and C (B and C don't overlap each other).
    overlapping = Schedule(
        entries=[
            _make_entry("B1", "T1", start=_dt(9, 0), end=_dt(12, 0), duration_min=180),
            _make_entry("B2", "T2", start=_dt(9, 30), end=_dt(10, 0), duration_min=30),
            _make_entry("B3", "T3", start=_dt(10, 30), end=_dt(11, 0), duration_min=30),
        ]
    )
    violations = check_overlaps(world, overlapping)
    pairs = {tuple(v.booking_ids) for v in violations}
    assert pairs == {("B1", "B2"), ("B1", "B3")}
    assert all(v.code == ViolationCode.OVERLAP for v in violations)


def test_travel_buffer_boundaries_same_home_same_area_diff_area() -> None:
    world = _base_world()

    # Same home: 0 min buffer allowed.
    same_home = Schedule(
        entries=[
            _make_entry("B1", "T1", household_id="HH1", start=_dt(9, 0), end=_dt(10, 0)),
            _make_entry("B2", "T2", household_id="HH1", start=_dt(10, 0), end=_dt(11, 0)),
        ]
    )
    assert check_travel_buffers(world, same_home) == []

    # Same area (HH1 -> HH2, both HSR Layout): 30 min passes, 29 min fails.
    same_area_30 = Schedule(
        entries=[
            _make_entry("B1", "T1", household_id="HH1", start=_dt(9, 0), end=_dt(10, 0)),
            _make_entry("B2", "T2", household_id="HH2", start=_dt(10, 30), end=_dt(11, 30)),
        ]
    )
    assert check_travel_buffers(world, same_area_30) == []

    same_area_29 = Schedule(
        entries=[
            _make_entry("B1", "T1", household_id="HH1", start=_dt(9, 0), end=_dt(10, 0)),
            _make_entry("B2", "T2", household_id="HH2", start=_dt(10, 29), end=_dt(11, 29)),
        ]
    )
    v29 = check_travel_buffers(world, same_area_29)
    assert len(v29) == 1
    assert v29[0].code == ViolationCode.TRAVEL_BUFFER
    assert v29[0].booking_ids == ["B1", "B2"]

    # Different areas (HH1 HSR -> HH3 Koramangala): 45 min passes, 44 min fails.
    diff_area_45 = Schedule(
        entries=[
            _make_entry("B1", "T1", helper_id="H3", household_id="HH1", start=_dt(9), end=_dt(10)),
            _make_entry(
                "B2", "T2", helper_id="H3", household_id="HH3", start=_dt(10, 45), end=_dt(11, 45)
            ),
        ]
    )
    assert check_travel_buffers(world, diff_area_45) == []

    diff_area_44 = Schedule(
        entries=[
            _make_entry("B1", "T1", helper_id="H3", household_id="HH1", start=_dt(9), end=_dt(10)),
            _make_entry(
                "B2", "T2", helper_id="H3", household_id="HH3", start=_dt(10, 44), end=_dt(11, 44)
            ),
        ]
    )
    v44 = check_travel_buffers(world, diff_area_44)
    assert len(v44) == 1
    assert v44[0].code == ViolationCode.TRAVEL_BUFFER

    # Overlapping different-home bookings are handled by OVERLAP, not TRAVEL_BUFFER.
    overlap_diff = Schedule(
        entries=[
            _make_entry("B1", "T1", household_id="HH1", start=_dt(9, 0), end=_dt(10, 0)),
            _make_entry("B2", "T2", household_id="HH2", start=_dt(9, 30), end=_dt(10, 30)),
        ]
    )
    assert check_travel_buffers(world, overlap_diff) == []

    # Unknown task safely skipped by travel buffer check.
    missing_task = Schedule(
        entries=[
            ScheduledBooking(
                booking=Booking(
                    id="B1", task_id="MISSING", helper_id="H1", start=_dt(9), end=_dt(10)
                ),
                task=None,
            ),
            _make_entry("B2", "T2", household_id="HH2", start=_dt(10, 5), end=_dt(11, 5)),
        ]
    )
    assert check_travel_buffers(world, missing_task) == []


def test_skill_mismatch_and_area_not_served() -> None:
    world = _base_world()

    # Skill pass & fail
    ok = Schedule(entries=[_make_entry(helper_id="H1", skills={Skill.CLEANING})])
    assert check_skill_mismatches(world, ok) == []

    bad_skill = Schedule(
        entries=[_make_entry(helper_id="H1", task_type=TaskType.COOKING, skills={Skill.COOKING})]
    )
    sv = check_skill_mismatches(world, bad_skill)
    assert [v.code for v in sv] == [ViolationCode.SKILL_MISMATCH]

    # Area pass, fail, and unknown household
    assert check_area_not_served(world, ok) == []

    bad_area = Schedule(entries=[_make_entry(helper_id="H1", household_id="HH3")])
    av = check_area_not_served(world, bad_area)
    assert [v.code for v in av] == [ViolationCode.AREA_NOT_SERVED]

    unknown_hh = Schedule(entries=[_make_entry(helper_id="H1", household_id="HH_UNKNOWN")])
    uv = check_area_not_served(world, unknown_hh)
    assert [v.code for v in uv] == [ViolationCode.AREA_NOT_SERVED]


def test_outside_window_edges_and_violations() -> None:
    world = _base_world()

    # Exact window edges pass.
    exact = Schedule(
        entries=[
            _make_entry(
                start=_dt(8, 0),
                end=_dt(10, 0),
                window_start=_dt(8, 0),
                window_end=_dt(10, 0),
                duration_min=120,
            )
        ]
    )
    assert check_outside_window(world, exact) == []

    too_early = Schedule(
        entries=[
            _make_entry(
                start=_dt(7, 59),
                end=_dt(8, 59),
                window_start=_dt(8, 0),
                window_end=_dt(12, 0),
                duration_min=60,
            )
        ]
    )
    assert [v.code for v in check_outside_window(world, too_early)] == [
        ViolationCode.OUTSIDE_WINDOW
    ]

    too_late = Schedule(
        entries=[
            _make_entry(
                start=_dt(11, 1),
                end=_dt(12, 1),
                window_start=_dt(8, 0),
                window_end=_dt(12, 0),
                duration_min=60,
            )
        ]
    )
    assert [v.code for v in check_outside_window(world, too_late)] == [ViolationCode.OUTSIDE_WINDOW]


def test_outside_working_hours_edges_off_day_and_midnight() -> None:
    world = _base_world()

    # Exact working hours edges (08:00..20:00) pass.
    at_start = Schedule(entries=[_make_entry(start=_dt(8, 0), end=_dt(9, 0))])
    at_end = Schedule(
        entries=[
            _make_entry(
                start=_dt(19, 0),
                end=_dt(20, 0),
                window_start=_dt(17, 0),
                window_end=_dt(21, 0),
            )
        ]
    )
    assert check_outside_working_hours(world, at_start) == []
    assert check_outside_working_hours(world, at_end) == []

    # 1 min before start / after end fail.
    before_start = Schedule(entries=[_make_entry(start=_dt(7, 59), end=_dt(8, 59))])
    after_end = Schedule(
        entries=[
            _make_entry(
                start=_dt(19, 1),
                end=_dt(20, 1),
                window_start=_dt(17, 0),
                window_end=_dt(21, 0),
            )
        ]
    )
    assert [v.code for v in check_outside_working_hours(world, before_start)] == [
        ViolationCode.OUTSIDE_WORKING_HOURS
    ]
    assert [v.code for v in check_outside_working_hours(world, after_end)] == [
        ViolationCode.OUTSIDE_WORKING_HOURS
    ]

    # Off day (Sunday = day_offset 6) fails for Mon-Sat helper H1.
    sunday = Schedule(
        entries=[
            _make_entry(
                start=_dt(9, 0, day_offset=6),
                end=_dt(10, 0, day_offset=6),
                window_start=_dt(8, 0, day_offset=6),
                window_end=_dt(12, 0, day_offset=6),
            )
        ]
    )
    assert [v.code for v in check_outside_working_hours(world, sunday)] == [
        ViolationCode.OUTSIDE_WORKING_HOURS
    ]

    # Midnight-crossing booking fails (23:00 Mon -> 00:00 Tue and 23:00 Mon -> 01:00 Tue).
    midnight_end = Schedule(
        entries=[
            _make_entry(
                start=_dt(23, 0, day_offset=0),
                end=_dt(0, 0, day_offset=1),
                window_start=_dt(22, 0, day_offset=0),
                window_end=_dt(2, 0, day_offset=1),
                duration_min=60,
            )
        ]
    )
    assert [v.code for v in check_outside_working_hours(world, midnight_end)] == [
        ViolationCode.OUTSIDE_WORKING_HOURS
    ]

    # Starting at 00:00 IST passes if helper explicitly works from 00:00.
    night_world = WorldState(
        helpers=[
            Helper(
                id="H_NIGHT",
                name="Night Helper",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT},
                working_hours={0: WorkingHours(start=time(0, 0), end=time(6, 0))},
                daily_cap_minutes=120,
            )
        ],
        households=world.households,
    )
    at_midnight_start = Schedule(
        entries=[
            _make_entry(
                helper_id="H_NIGHT",
                start=_dt(0, 0),
                end=_dt(1, 0),
                window_start=_dt(0, 0),
                window_end=_dt(2, 0),
                duration_min=60,
            )
        ]
    )
    assert check_outside_working_hours(night_world, at_midnight_start) == []


def test_daily_cap_exact_exceeded_and_midnight_split() -> None:
    world = _base_world()  # H1 daily_cap_minutes = 360

    # Exactly 360 min (180 + 180) passes.
    exact_cap = Schedule(
        entries=[
            _make_entry(
                "B1",
                "T1",
                start=_dt(8, 0),
                end=_dt(11, 0),
                window_start=_dt(8, 0),
                window_end=_dt(12, 0),
                duration_min=180,
            ),
            _make_entry(
                "B2",
                "T2",
                start=_dt(12, 0),
                end=_dt(15, 0),
                window_start=_dt(12, 0),
                window_end=_dt(16, 0),
                duration_min=180,
            ),
        ]
    )
    assert check_daily_cap(world, exact_cap) == []

    # 361 min fails.
    over_cap = Schedule(
        entries=[
            exact_cap.entries[0],
            _make_entry(
                "B2",
                "T2",
                start=_dt(12, 0),
                end=_dt(15, 1),
                window_start=_dt(12, 0),
                window_end=_dt(16, 0),
                duration_min=181,
            ),
        ]
    )
    cap_v = check_daily_cap(world, over_cap)
    assert len(cap_v) == 1
    assert cap_v[0].code == ViolationCode.DAILY_CAP_EXCEEDED
    assert cap_v[0].booking_ids == ["B1", "B2"]

    # Midnight split: 23:00 Mon -> 01:00 Tue = 60 min Mon + 60 min Tue.
    small_cap_world = WorldState(
        helpers=[
            Helper(
                id="H1",
                name="Priya S",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT},
                working_hours={0: WorkingHours(start=time(0, 0), end=time(23, 59))},
                daily_cap_minutes=90,
            )
        ],
        households=world.households,
    )
    overnight = Schedule(
        entries=[
            _make_entry(
                "B_NIGHT",
                "T_NIGHT",
                start=_dt(23, 0, day_offset=0),
                end=_dt(1, 0, day_offset=1),
                window_start=_dt(22, 0, day_offset=0),
                window_end=_dt(2, 0, day_offset=1),
                duration_min=120,
            )
        ]
    )
    assert check_daily_cap(small_cap_world, overnight) == []

    overnight_plus_mon = Schedule(
        entries=[
            _make_entry("B_DAY", "T_DAY", start=_dt(10, 0), end=_dt(11, 0), duration_min=60),
            overnight.entries[0],
        ]
    )
    mon_cap = check_daily_cap(small_cap_world, overnight_plus_mon)
    assert len(mon_cap) == 1
    assert mon_cap[0].code == ViolationCode.DAILY_CAP_EXCEEDED


def test_duration_mismatch_unknown_refs_and_cancelled_ignored() -> None:
    world = _base_world()

    # Duration pass & fail
    assert check_duration_mismatch(world, Schedule(entries=[_make_entry()])) == []
    bad_dur = Schedule(entries=[_make_entry(start=_dt(9, 0), end=_dt(9, 45), duration_min=60)])
    assert [v.code for v in check_duration_mismatch(world, bad_dur)] == [
        ViolationCode.DURATION_MISMATCH
    ]

    # Unknown helper & unknown/mismatched task
    unknown_helper = Schedule(entries=[_make_entry(helper_id="H_NOPE")])
    assert [v.code for v in check_unknown_helpers(world, unknown_helper)] == [
        ViolationCode.UNKNOWN_HELPER
    ]
    assert validate_schedule(world, unknown_helper)[0].code == ViolationCode.UNKNOWN_HELPER

    missing_task = Schedule.from_bookings_and_tasks(
        [Booking(id="B1", task_id="T_MISSING", helper_id="H1", start=_dt(9), end=_dt(10))],
        [],
    )
    assert [v.code for v in check_unknown_tasks(world, missing_task)] == [
        ViolationCode.UNKNOWN_TASK
    ]
    assert [v.code for v in validate_schedule(world, missing_task)] == [ViolationCode.UNKNOWN_TASK]

    # Cancelled bookings are completely ignored, while pending_approval counts.
    cancelled_bad = _make_entry(
        booking_id="B_CANCEL",
        helper_id="H_NOPE",
        start=_dt(7, 0),
        end=_dt(7, 30),
        duration_min=60,
        status=BookingStatus.CANCELLED,
    )
    assert validate_schedule(world, Schedule(entries=[cancelled_bad])) == []

    pending_bad = _make_entry(
        booking_id="B_PEND",
        helper_id="H_NOPE",
        status=BookingStatus.PENDING_APPROVAL,
    )
    assert [v.code for v in validate_schedule(world, Schedule(entries=[pending_bad]))] == [
        ViolationCode.UNKNOWN_HELPER
    ]


def test_continuity_rate_and_fairness_metrics() -> None:
    world = _base_world()

    # Empty schedule
    empty = Schedule()
    assert continuity_rate(world, empty) == 0.0
    empty_f = fairness(world, empty)
    assert empty_f.booked_minutes == {}
    assert empty_f.max_min_ratio is None
    assert empty_f.std_dev == 0.0

    # H1 served HH1 (5x); H1 has times_served=0 for HH2 (not counted); unknown task not counted.
    mixed = Schedule(
        entries=[
            _make_entry("B1", "T1", helper_id="H1", household_id="HH1", start=_dt(9), end=_dt(10)),
            _make_entry("B2", "T2", helper_id="H1", household_id="HH2", start=_dt(11), end=_dt(12)),
            ScheduledBooking(
                booking=Booking(id="B3", task_id="T_X", helper_id="H1", start=_dt(13), end=_dt(14)),
                task=None,
            ),
            _make_entry(
                "B4",
                "T4",
                helper_id="H2",
                household_id="HH3",
                status=BookingStatus.CANCELLED,
            ),
        ]
    )
    assert math.isclose(continuity_rate(world, mixed), 1.0 / 3.0)

    # Fairness across CLEANING-capable helpers (H1 and H3 in _base_world)
    even = Schedule(
        entries=[
            _make_entry("B1", "T1", helper_id="H1", start=_dt(9), end=_dt(10)),
            _make_entry("B2", "T2", helper_id="H3", start=_dt(9), end=_dt(10)),
        ]
    )
    ef = fairness(world, even)
    assert ef.booked_minutes == {"H1": 60.0, "H3": 60.0}
    assert ef.max_min_ratio == 1.0
    assert ef.std_dev == 0.0

    uneven = Schedule(
        entries=[
            _make_entry("B1", "T1", helper_id="H1", start=_dt(9), end=_dt(11), duration_min=120),
            _make_entry("B2", "T2", helper_id="H3", start=_dt(9), end=_dt(10), duration_min=60),
        ]
    )
    uf = fairness(world, uneven)
    assert uf.booked_minutes == {"H1": 120.0, "H3": 60.0}
    assert uf.max_min_ratio == 2.0
    assert math.isclose(uf.std_dev, 30.0)

    # One eligible helper has 0 min -> max_min_ratio is None.
    idle = Schedule(entries=[_make_entry("B1", "T1", helper_id="H1", start=_dt(9), end=_dt(10))])
    idle_f = fairness(world, idle)
    assert idle_f.booked_minutes == {"H1": 60.0, "H3": 0.0}
    assert idle_f.max_min_ratio is None
    assert math.isclose(idle_f.std_dev, 30.0)

    # Task assigned to unknown helper -> all eligible helpers have 0 min -> ratio 1.0.
    zero_all = Schedule(
        entries=[_make_entry("B1", "T1", helper_id="H_UNKNOWN", start=_dt(9), end=_dt(10))]
    )
    zf = fairness(world, zero_all)
    assert zf.booked_minutes == {"H1": 0.0, "H3": 0.0}
    assert zf.max_min_ratio == 1.0
    assert zf.std_dev == 0.0


def test_schedule_diff_and_churn() -> None:
    b1 = _make_entry("B1", "T1", helper_id="H1", start=_dt(9, 0), end=_dt(10, 0))
    b2 = _make_entry("B2", "T2", helper_id="H3", start=_dt(11, 0), end=_dt(12, 0))
    b3 = _make_entry("B3", "T3", helper_id="H2", household_id="HH3", start=_dt(13), end=_dt(14))

    before = Schedule(entries=[b1, b2, b3])
    assert schedule_diff(before, before).added == []
    assert schedule_diff(before, before).removed == []
    assert schedule_diff(before, before).changed == []
    assert churn(before, before, affected_booking_ids={"B1"}) == 0

    b1_reassigned = _make_entry("B1", "T1", helper_id="H3", start=_dt(9, 0), end=_dt(10, 0))
    b2_shifted = _make_entry("B2", "T2", helper_id="H3", start=_dt(12, 0), end=_dt(13, 0))
    b3_cancelled = _make_entry(
        "B3",
        "T3",
        helper_id="H2",
        household_id="HH3",
        start=_dt(13),
        end=_dt(14),
        status=BookingStatus.CANCELLED,
    )
    b4_new = _make_entry("B4", "T4", helper_id="H1", start=_dt(15, 0), end=_dt(16, 0))

    after = Schedule(entries=[b1_reassigned, b2_shifted, b3_cancelled, b4_new])
    diff = schedule_diff(before, after)

    assert [e.booking.id for e in diff.added] == ["B4"]
    assert [e.booking.id for e in diff.removed] == ["B3"]
    assert [(c.booking_id, c.helper_changed, c.time_changed) for c in diff.changed] == [
        ("B1", True, False),
        ("B2", False, True),
    ]

    # B1 is affected -> only B2 counts as churn (1).
    assert churn(before, after, affected_booking_ids={"B1"}) == 1
    # Both B1 and B2 affected -> churn is 0.
    assert churn(before, after, affected_booking_ids={"B1", "B2"}) == 0
    # Neither affected -> churn is 2.
    assert churn(before, after, affected_booking_ids=set()) == 2


@st.composite
def _random_booking_specs(draw: st.DrawFn) -> list[tuple[str, int, int, BookingStatus]]:
    n = draw(st.integers(min_value=0, max_value=12))
    specs: list[tuple[str, int, int, BookingStatus]] = []
    for _ in range(n):
        helper_id = draw(st.sampled_from(["H1", "H2", "H3", "H_UNKNOWN"]))
        start_min = draw(st.integers(min_value=0, max_value=7 * 24 * 60 - 15))
        duration = draw(st.integers(min_value=15, max_value=300))
        status = draw(st.sampled_from(list(BookingStatus)))
        specs.append((helper_id, start_min, duration, status))
    return specs


@settings(max_examples=100, deadline=None)
@given(specs=_random_booking_specs())
def test_hypothesis_overlap_matches_brute_force_and_validate_never_crashes(
    specs: list[tuple[str, int, int, BookingStatus]],
) -> None:
    world = _base_world()
    base = datetime(2026, 12, 14, 0, 0, tzinfo=IST)
    entries: list[ScheduledBooking] = []
    for idx, (helper_id, start_min, duration, status) in enumerate(specs):
        b_start = base + timedelta(minutes=start_min)
        b_end = b_start + timedelta(minutes=duration)
        hh_id = ["HH1", "HH2", "HH3", "HH_UNKNOWN"][idx % 4]
        task: Task | None = (
            None
            if idx % 7 == 6
            else Task(
                id=f"T{idx}",
                household_id=hh_id,
                type=TaskType.CLEANING,
                duration_min=duration,
                required_skills={Skill.CLEANING},
                window_start=b_start,
                window_end=b_end,
                source_request_id="REQ_PROP",
            )
        )
        entries.append(
            ScheduledBooking(
                booking=Booking(
                    id=f"B{idx}",
                    task_id=f"T{idx}",
                    helper_id=helper_id,
                    start=b_start,
                    end=b_end,
                    status=status,
                ),
                task=task,
            )
        )

    schedule = Schedule(entries=entries)

    # Brute-force overlap check on active bookings.
    active = [e.booking for e in entries if e.booking.status != BookingStatus.CANCELLED]
    brute_pairs: set[frozenset[str]] = set()
    for i, b1 in enumerate(active):
        for b2 in active[i + 1 :]:
            if b1.helper_id == b2.helper_id and b1.start < b2.end and b2.start < b1.end:
                brute_pairs.add(frozenset({b1.id, b2.id}))

    reported = check_overlaps(world, schedule)
    reported_pairs = {frozenset(v.booking_ids) for v in reported}
    assert reported_pairs == brute_pairs
    assert bool(reported) == bool(brute_pairs)

    # Full validation and soft metrics must never raise on arbitrary inputs.
    violations = validate_schedule(world, schedule)
    assert isinstance(violations, list)
    rate = continuity_rate(world, schedule)
    assert 0.0 <= rate <= 1.0
    metrics = fairness(world, schedule)
    assert metrics.std_dev >= 0.0
