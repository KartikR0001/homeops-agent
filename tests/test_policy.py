"""Unit tests for homeops/policy.py approval gate rules."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from homeops.constraints import Schedule, ScheduledBooking
from homeops.models import (
    AssignmentHistory,
    Booking,
    BookingStatus,
    Skill,
    Task,
    TaskType,
)
from homeops.policy import ApprovalReason, approval_reasons, schedule_approval_reasons
from homeops.time_rules import IST

MONDAY = date(2026, 12, 14)


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(MONDAY.year, MONDAY.month, MONDAY.day, hour, minute, tzinfo=IST)


def _entry(
    booking_id: str = "B1",
    task_id: str = "T1",
    helper_id: str = "H1",
    household_id: str = "HH1",
    start: datetime | None = None,
    duration_min: int = 60,
    status: BookingStatus = BookingStatus.PLANNED,
) -> ScheduledBooking:
    b_start = start or _dt(9, 0)
    b_end = b_start + timedelta(minutes=duration_min)
    return ScheduledBooking(
        booking=Booking(
            id=booking_id,
            task_id=task_id,
            helper_id=helper_id,
            start=b_start,
            end=b_end,
            status=status,
        ),
        task=Task(
            id=task_id,
            household_id=household_id,
            type=TaskType.CLEANING,
            duration_min=duration_min,
            required_skills={Skill.CLEANING},
            window_start=_dt(8, 0),
            window_end=_dt(20, 0),
            source_request_id="REQ1",
        ),
    )


def _history() -> list[AssignmentHistory]:
    return [
        AssignmentHistory(household_id="HH1", helper_id="H1", times_served=5),
        AssignmentHistory(household_id="HH1", helper_id="H2", times_served=2),
        AssignmentHistory(household_id="HH1", helper_id="H3", times_served=0),
        AssignmentHistory(household_id="HH2", helper_id="H1", times_served=3),
    ]


def test_no_change_and_inactive_pairs_need_no_approval() -> None:
    history = _history()
    b = _entry(helper_id="H1", household_id="HH1", start=_dt(9, 0))
    assert approval_reasons(b, b, history) == []
    assert approval_reasons(None, None, history) == []

    cancelled = _entry(status=BookingStatus.CANCELLED)
    assert approval_reasons(cancelled, None, history) == []
    assert approval_reasons(cancelled, cancelled, history) == []


def test_helper_moved_household_fires_and_does_not_fire() -> None:
    history = _history()
    before = _entry(helper_id="H1", household_id="HH1", start=_dt(9, 0))
    # H1 served HH2 before (times_served=3), so ONLY HELPER_MOVED_HOUSEHOLD should fire.
    moved_known = _entry(helper_id="H1", household_id="HH2", start=_dt(9, 0))
    assert approval_reasons(before, moved_known, history) == [ApprovalReason.HELPER_MOVED_HOUSEHOLD]

    # Different helper at same household (H2 served HH1 before): does NOT fire moved household.
    swapped_known = _entry(helper_id="H2", household_id="HH1", start=_dt(9, 0))
    assert approval_reasons(before, swapped_known, history) == []


def test_time_shift_over_2h_boundary_both_directions() -> None:
    history = _history()
    before = _entry(helper_id="H1", household_id="HH1", start=_dt(12, 0))

    # Exactly +2h and -2h do NOT fire.
    assert approval_reasons(before, _entry(start=_dt(14, 0)), history) == []
    assert approval_reasons(before, _entry(start=_dt(10, 0)), history) == []

    # +2h 01m and -2h 01m DO fire.
    assert approval_reasons(before, _entry(start=_dt(14, 1)), history) == [
        ApprovalReason.TIME_SHIFT_OVER_2H
    ]
    assert approval_reasons(before, _entry(start=_dt(9, 59)), history) == [
        ApprovalReason.TIME_SHIFT_OVER_2H
    ]


def test_new_helper_for_household_fires_and_does_not_fire() -> None:
    history = _history()

    # New booking (before=None): H1 has served HH1 -> no approval; H3 (0x) and H9 (absent) -> fires.
    assert approval_reasons(None, _entry(helper_id="H1", household_id="HH1"), history) == []
    assert approval_reasons(None, _entry(helper_id="H3", household_id="HH1"), history) == [
        ApprovalReason.NEW_HELPER_FOR_HOUSEHOLD
    ]
    assert approval_reasons(None, _entry(helper_id="H9", household_id="HH1"), history) == [
        ApprovalReason.NEW_HELPER_FOR_HOUSEHOLD
    ]

    # Reassignment from H1 -> H9 at HH1 fires NEW_HELPER_FOR_HOUSEHOLD.
    before = _entry(helper_id="H1", household_id="HH1")
    after = _entry(helper_id="H9", household_id="HH1")
    assert approval_reasons(before, after, history) == [ApprovalReason.NEW_HELPER_FOR_HOUSEHOLD]

    # Same helper H9 shifting by 30 min at HH1 does NOT re-fire NEW_HELPER_FOR_HOUSEHOLD.
    b_unseen = _entry(helper_id="H9", household_id="HH1", start=_dt(9, 0))
    a_unseen = _entry(helper_id="H9", household_id="HH1", start=_dt(9, 30))
    assert approval_reasons(b_unseen, a_unseen, history) == []


def test_task_dropped_fires_on_none_or_cancelled() -> None:
    history = _history()
    before = _entry(helper_id="H1", household_id="HH1")
    assert approval_reasons(before, None, history) == [ApprovalReason.TASK_DROPPED]

    cancelled = _entry(helper_id="H1", household_id="HH1", status=BookingStatus.CANCELLED)
    assert approval_reasons(before, cancelled, history) == [ApprovalReason.TASK_DROPPED]


def test_multiple_rules_combined() -> None:
    history = _history()
    before = _entry(helper_id="H1", household_id="HH1", start=_dt(9, 0))
    # H1 moved to HH3 (never served HH3) AND shifted +3h -> 3 rules fire.
    after = _entry(helper_id="H1", household_id="HH3", start=_dt(12, 0))
    assert approval_reasons(before, after, history) == [
        ApprovalReason.HELPER_MOVED_HOUSEHOLD,
        ApprovalReason.TIME_SHIFT_OVER_2H,
        ApprovalReason.NEW_HELPER_FOR_HOUSEHOLD,
    ]


def test_schedule_approval_reasons_covers_replacements_drops_and_helper_moves() -> None:
    history = _history()

    # Replacement booking for the same task_id with known helper within 2h -> no approval.
    before = Schedule(entries=[_entry("B1", "T1", helper_id="H1", household_id="HH1")])
    replaced_ok = Schedule(
        entries=[_entry("B1_NEW", "T1", helper_id="H2", household_id="HH1", start=_dt(10, 0))]
    )
    assert schedule_approval_reasons(before, replaced_ok, history) == []

    # Task dropped with no replacement -> TASK_DROPPED.
    assert schedule_approval_reasons(before, Schedule(), history) == [ApprovalReason.TASK_DROPPED]

    # Newly added booking for unseen helper -> NEW_HELPER_FOR_HOUSEHOLD.
    added_unseen = Schedule(
        entries=[
            before.entries[0],
            _entry("B2", "T2", helper_id="H9", household_id="HH1", start=_dt(13, 0)),
        ]
    )
    assert schedule_approval_reasons(before, added_unseen, history) == [
        ApprovalReason.NEW_HELPER_FOR_HOUSEHOLD
    ]

    # Cross-booking helper move via removed+added: H1 drops HH1 and takes HH2.
    moved_via_drop_add = Schedule(
        entries=[_entry("B2", "T2", helper_id="H1", household_id="HH2", start=_dt(9, 0))]
    )
    assert schedule_approval_reasons(before, moved_via_drop_add, history) == [
        ApprovalReason.HELPER_MOVED_HOUSEHOLD,
        ApprovalReason.TASK_DROPPED,
    ]

    # Cross-booking helper swap via changed bookings: H1 moves from B1(HH1) to B2(HH2).
    before_two = Schedule(
        entries=[
            _entry("B1", "T1", helper_id="H1", household_id="HH1", start=_dt(9, 0)),
            _entry("B2", "T2", helper_id="H2", household_id="HH2", start=_dt(9, 0)),
        ]
    )
    after_swapped = Schedule(
        entries=[
            _entry("B1", "T1", helper_id="H2", household_id="HH1", start=_dt(9, 0)),
            _entry("B2", "T2", helper_id="H1", household_id="HH2", start=_dt(9, 0)),
        ]
    )
    assert schedule_approval_reasons(before_two, after_swapped, history) == [
        ApprovalReason.HELPER_MOVED_HOUSEHOLD
    ]
