"""Deterministic scheduling constraints, soft metrics, and change analysis.

Single source of truth shared by the agent validator and the eval harness.
Pure functions only: no database access, no LLM calls, no I/O.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from enum import StrEnum

from pydantic import BaseModel, Field

from homeops.models import (
    AssignmentHistory,
    Booking,
    BookingStatus,
    Helper,
    Household,
    Skill,
    Task,
)
from homeops.time_rules import IST

ACTIVE_BOOKING_STATUSES: frozenset[BookingStatus] = frozenset(
    {BookingStatus.PLANNED, BookingStatus.PENDING_APPROVAL}
)
SAME_AREA_TRAVEL_BUFFER_MIN = 30
DIFF_AREA_TRAVEL_BUFFER_MIN = 45


class ViolationCode(StrEnum):
    """Hard constraint violation codes."""

    OVERLAP = "OVERLAP"
    TRAVEL_BUFFER = "TRAVEL_BUFFER"
    SKILL_MISMATCH = "SKILL_MISMATCH"
    AREA_NOT_SERVED = "AREA_NOT_SERVED"
    OUTSIDE_WINDOW = "OUTSIDE_WINDOW"
    OUTSIDE_WORKING_HOURS = "OUTSIDE_WORKING_HOURS"
    DAILY_CAP_EXCEEDED = "DAILY_CAP_EXCEEDED"
    DURATION_MISMATCH = "DURATION_MISMATCH"
    UNKNOWN_HELPER = "UNKNOWN_HELPER"
    UNKNOWN_TASK = "UNKNOWN_TASK"


class Violation(BaseModel):
    """A single hard-constraint violation discovered in a schedule."""

    code: ViolationCode
    booking_ids: list[str]
    helper_id: str | None = None
    message: str


class WorldState(BaseModel):
    """Pure in-memory snapshot of helpers, households, and assignment history."""

    helpers: list[Helper] = Field(default_factory=list)
    households: list[Household] = Field(default_factory=list)
    history: list[AssignmentHistory] = Field(default_factory=list)

    def helper_map(self) -> dict[str, Helper]:
        return {h.id: h for h in self.helpers}

    def household_map(self) -> dict[str, Household]:
        return {hh.id: hh for hh in self.households}

    def history_map(self) -> dict[tuple[str, str], int]:
        counts: dict[tuple[str, str], int] = {}
        for item in self.history:
            key = (item.household_id, item.helper_id)
            counts[key] = counts.get(key, 0) + item.times_served
        return counts


class ScheduledBooking(BaseModel):
    """A booking paired with its resolved task (or None if task reference is missing)."""

    booking: Booking
    task: Task | None = None

    def resolved_task(self) -> Task | None:
        """Return task only when present and matching booking.task_id."""
        if self.task is not None and self.task.id == self.booking.task_id:
            return self.task
        return None


class Schedule(BaseModel):
    """A list of bookings joined with their tasks."""

    entries: list[ScheduledBooking] = Field(default_factory=list)

    @classmethod
    def from_bookings_and_tasks(cls, bookings: list[Booking], tasks: list[Task]) -> Schedule:
        """Join bookings with tasks by task_id; unmatched bookings retain task=None."""
        task_by_id = {t.id: t for t in tasks}
        return cls(
            entries=[ScheduledBooking(booking=b, task=task_by_id.get(b.task_id)) for b in bookings]
        )

    def active_entries(self) -> list[ScheduledBooking]:
        """Return only bookings with status planned or pending_approval."""
        return [e for e in self.entries if e.booking.status in ACTIVE_BOOKING_STATUSES]


class FairnessMetrics(BaseModel):
    """Workload distribution metrics across eligible helpers."""

    booked_minutes: dict[str, float] = Field(default_factory=dict)
    max_min_ratio: float | None = None
    std_dev: float = 0.0


class BookingChange(BaseModel):
    """A booking present in both schedules whose helper or time interval changed."""

    booking_id: str
    before: ScheduledBooking
    after: ScheduledBooking
    helper_changed: bool
    time_changed: bool


class ScheduleDiff(BaseModel):
    """Structured difference between two schedules (active bookings only)."""

    added: list[ScheduledBooking] = Field(default_factory=list)
    removed: list[ScheduledBooking] = Field(default_factory=list)
    changed: list[BookingChange] = Field(default_factory=list)


def _split_duration_by_ist_day(start: datetime, end: datetime) -> list[tuple[date, timedelta]]:
    """Split a time interval [start, end) across Asia/Kolkata calendar days."""
    cur = start.astimezone(IST)
    end_ist = end.astimezone(IST)
    parts: list[tuple[date, timedelta]] = []
    while cur < end_ist:
        next_midnight = datetime.combine(cur.date() + timedelta(days=1), time(0, 0), tzinfo=IST)
        seg_end = min(end_ist, next_midnight)
        parts.append((cur.date(), seg_end - cur))
        cur = seg_end
    return parts


def check_unknown_helpers(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check that every active booking references a known helper."""
    helpers = world.helper_map()
    violations: list[Violation] = []
    for entry in schedule.active_entries():
        b = entry.booking
        if b.helper_id not in helpers:
            violations.append(
                Violation(
                    code=ViolationCode.UNKNOWN_HELPER,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=f"Booking {b.id} references unknown helper {b.helper_id}",
                )
            )
    return violations


def check_unknown_tasks(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check that every active booking is joined with a matching task."""
    _ = world
    violations: list[Violation] = []
    for entry in schedule.active_entries():
        b = entry.booking
        if entry.resolved_task() is None:
            violations.append(
                Violation(
                    code=ViolationCode.UNKNOWN_TASK,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=f"Booking {b.id} references unknown or mismatched task {b.task_id}",
                )
            )
    return violations


def check_overlaps(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check for overlapping active bookings assigned to the same helper."""
    _ = world
    by_helper: dict[str, list[ScheduledBooking]] = defaultdict(list)
    for entry in schedule.active_entries():
        by_helper[entry.booking.helper_id].append(entry)

    violations: list[Violation] = []
    for helper_id in sorted(by_helper):
        ordered = sorted(
            by_helper[helper_id],
            key=lambda e: (e.booking.start, e.booking.end, e.booking.id),
        )
        for i, first in enumerate(ordered):
            for second in ordered[i + 1 :]:
                if second.booking.start >= first.booking.end:
                    break
                violations.append(
                    Violation(
                        code=ViolationCode.OVERLAP,
                        booking_ids=[first.booking.id, second.booking.id],
                        helper_id=helper_id,
                        message=(
                            f"Helper {helper_id} has overlapping bookings "
                            f"{first.booking.id} and {second.booking.id}"
                        ),
                    )
                )
    return violations


def check_travel_buffers(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check travel buffer between back-to-back bookings in different homes."""
    households = world.household_map()
    by_helper: dict[str, list[ScheduledBooking]] = defaultdict(list)
    for entry in schedule.active_entries():
        by_helper[entry.booking.helper_id].append(entry)

    violations: list[Violation] = []
    for helper_id in sorted(by_helper):
        ordered = sorted(
            by_helper[helper_id],
            key=lambda e: (e.booking.start, e.booking.end, e.booking.id),
        )
        for prev, curr in zip(ordered, ordered[1:], strict=False):
            if curr.booking.start < prev.booking.end:
                # Overlapping bookings are reported by check_overlaps.
                continue
            prev_task = prev.resolved_task()
            curr_task = curr.resolved_task()
            if prev_task is None or curr_task is None:
                continue
            if prev_task.household_id == curr_task.household_id:
                continue

            prev_hh = households.get(prev_task.household_id)
            curr_hh = households.get(curr_task.household_id)
            same_area = prev_hh is not None and curr_hh is not None and prev_hh.area == curr_hh.area
            required_min = SAME_AREA_TRAVEL_BUFFER_MIN if same_area else DIFF_AREA_TRAVEL_BUFFER_MIN
            gap = curr.booking.start - prev.booking.end
            if gap < timedelta(minutes=required_min):
                gap_min = gap.total_seconds() / 60.0
                violations.append(
                    Violation(
                        code=ViolationCode.TRAVEL_BUFFER,
                        booking_ids=[prev.booking.id, curr.booking.id],
                        helper_id=helper_id,
                        message=(
                            f"Helper {helper_id} has only {gap_min:.1f} min between "
                            f"{prev.booking.id} ({prev_task.household_id}) and "
                            f"{curr.booking.id} ({curr_task.household_id}); "
                            f"requires {required_min} min"
                        ),
                    )
                )
    return violations


def check_skill_mismatches(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check that each assigned helper possesses all skills required by the task."""
    helpers = world.helper_map()
    violations: list[Violation] = []
    for entry in schedule.active_entries():
        b = entry.booking
        helper = helpers.get(b.helper_id)
        task = entry.resolved_task()
        if helper is None or task is None:
            continue
        missing = task.required_skills - helper.skills
        if missing:
            missing_str = ", ".join(sorted(s.value for s in missing))
            violations.append(
                Violation(
                    code=ViolationCode.SKILL_MISMATCH,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=(
                        f"Helper {helper.id} lacks required skill(s) [{missing_str}] "
                        f"for task {task.id}"
                    ),
                )
            )
    return violations


def check_area_not_served(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check that each assigned helper serves the task household's area."""
    helpers = world.helper_map()
    households = world.household_map()
    violations: list[Violation] = []
    for entry in schedule.active_entries():
        b = entry.booking
        helper = helpers.get(b.helper_id)
        task = entry.resolved_task()
        if helper is None or task is None:
            continue
        household = households.get(task.household_id)
        if household is None:
            violations.append(
                Violation(
                    code=ViolationCode.AREA_NOT_SERVED,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=(
                        f"Household {task.household_id} not found in world state for booking {b.id}"
                    ),
                )
            )
            continue
        if household.area not in helper.areas:
            violations.append(
                Violation(
                    code=ViolationCode.AREA_NOT_SERVED,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=(
                        f"Helper {helper.id} does not serve {household.area.value} "
                        f"for household {household.id}"
                    ),
                )
            )
    return violations


def check_outside_window(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check that each active booking fits completely inside its task's time window."""
    _ = world
    violations: list[Violation] = []
    for entry in schedule.active_entries():
        b = entry.booking
        task = entry.resolved_task()
        if task is None:
            continue
        if b.start < task.window_start or b.end > task.window_end:
            violations.append(
                Violation(
                    code=ViolationCode.OUTSIDE_WINDOW,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=(
                        f"Booking {b.id} ({b.start.isoformat()}..{b.end.isoformat()}) "
                        f"falls outside task {task.id} window "
                        f"({task.window_start.isoformat()}..{task.window_end.isoformat()})"
                    ),
                )
            )
    return violations


def check_outside_working_hours(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check that each active booking falls inside the helper's IST working hours."""
    helpers = world.helper_map()
    violations: list[Violation] = []
    for entry in schedule.active_entries():
        b = entry.booking
        helper = helpers.get(b.helper_id)
        if helper is None:
            continue
        start_ist = b.start.astimezone(IST)
        end_ist = b.end.astimezone(IST)
        if start_ist.date() != end_ist.date():
            violations.append(
                Violation(
                    code=ViolationCode.OUTSIDE_WORKING_HOURS,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=(
                        f"Booking {b.id} crosses midnight in Asia/Kolkata "
                        f"({start_ist.isoformat()}..{end_ist.isoformat()})"
                    ),
                )
            )
            continue
        wh = helper.working_hours.get(start_ist.weekday())
        if wh is None or start_ist.time() < wh.start or end_ist.time() > wh.end:
            violations.append(
                Violation(
                    code=ViolationCode.OUTSIDE_WORKING_HOURS,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=(
                        f"Booking {b.id} ({start_ist.strftime('%a %H:%M')}-"
                        f"{end_ist.strftime('%H:%M')}) is outside helper {helper.id} "
                        f"working hours"
                    ),
                )
            )
    return violations


def check_daily_cap(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check that no helper exceeds daily_cap_minutes on any IST calendar day."""
    helpers = world.helper_map()
    daily_totals: dict[tuple[str, date], timedelta] = defaultdict(timedelta)
    daily_bookings: dict[tuple[str, date], list[str]] = defaultdict(list)

    for entry in schedule.active_entries():
        b = entry.booking
        if b.helper_id not in helpers:
            continue
        for day, duration in _split_duration_by_ist_day(b.start, b.end):
            key = (b.helper_id, day)
            daily_totals[key] += duration
            if b.id not in daily_bookings[key]:
                daily_bookings[key].append(b.id)

    violations: list[Violation] = []
    for helper_id, day in sorted(daily_totals):
        helper = helpers[helper_id]
        total_td = daily_totals[(helper_id, day)]
        cap_td = timedelta(minutes=helper.daily_cap_minutes)
        if total_td > cap_td:
            total_min = total_td.total_seconds() / 60.0
            violations.append(
                Violation(
                    code=ViolationCode.DAILY_CAP_EXCEEDED,
                    booking_ids=sorted(daily_bookings[(helper_id, day)]),
                    helper_id=helper_id,
                    message=(
                        f"Helper {helper_id} booked for {total_min:.1f} min on "
                        f"{day.isoformat()}, exceeding cap of {helper.daily_cap_minutes} min"
                    ),
                )
            )
    return violations


def check_duration_mismatch(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Check that each active booking's duration equals its task's duration_min."""
    _ = world
    violations: list[Violation] = []
    for entry in schedule.active_entries():
        b = entry.booking
        task = entry.resolved_task()
        if task is None:
            continue
        actual = b.end - b.start
        expected = timedelta(minutes=task.duration_min)
        if actual != expected:
            actual_min = actual.total_seconds() / 60.0
            violations.append(
                Violation(
                    code=ViolationCode.DURATION_MISMATCH,
                    booking_ids=[b.id],
                    helper_id=b.helper_id,
                    message=(
                        f"Booking {b.id} duration is {actual_min:.1f} min, "
                        f"expected {task.duration_min} min for task {task.id}"
                    ),
                )
            )
    return violations


def validate_schedule(world: WorldState, schedule: Schedule) -> list[Violation]:
    """Run every hard-constraint check and return all violations."""
    violations: list[Violation] = []
    for check in (
        check_unknown_helpers,
        check_unknown_tasks,
        check_overlaps,
        check_travel_buffers,
        check_skill_mismatches,
        check_area_not_served,
        check_outside_window,
        check_outside_working_hours,
        check_daily_cap,
        check_duration_mismatch,
    ):
        violations.extend(check(world, schedule))
    return violations


def continuity_rate(world: WorldState, schedule: Schedule) -> float:
    """Return share of active bookings where the helper has previously served the household.

    Returns 0.0 when there are no active bookings.
    """
    active = schedule.active_entries()
    if not active:
        return 0.0
    history = world.history_map()
    matched = 0
    for entry in active:
        task = entry.resolved_task()
        if task is None:
            continue
        if history.get((task.household_id, entry.booking.helper_id), 0) > 0:
            matched += 1
    return matched / len(active)


def fairness(world: WorldState, schedule: Schedule) -> FairnessMetrics:
    """Compute per-helper booked minutes, max/min ratio, and std dev across eligible helpers.

    Eligible helpers are helpers in world.helpers who have at least one skill matching
    any required skill across the active bookings in the schedule.
    When an eligible helper has 0 booked minutes while another has >0, max_min_ratio is None.
    """
    active = schedule.active_entries()
    required_skills: set[Skill] = set()
    for entry in active:
        task = entry.resolved_task()
        if task is not None:
            required_skills.update(task.required_skills)

    eligible_helpers = sorted(
        (h for h in world.helpers if bool(h.skills & required_skills)),
        key=lambda h: h.id,
    )
    if not eligible_helpers:
        return FairnessMetrics(booked_minutes={}, max_min_ratio=None, std_dev=0.0)

    booked_minutes: dict[str, float] = {h.id: 0.0 for h in eligible_helpers}
    for entry in active:
        b = entry.booking
        if b.helper_id in booked_minutes:
            booked_minutes[b.helper_id] += (b.end - b.start).total_seconds() / 60.0

    values = list(booked_minutes.values())
    lo = min(values)
    hi = max(values)
    if hi == 0.0:
        ratio: float | None = 1.0
    elif lo == 0.0:
        ratio = None
    else:
        ratio = hi / lo

    return FairnessMetrics(
        booked_minutes=booked_minutes,
        max_min_ratio=ratio,
        std_dev=statistics.pstdev(values),
    )


def schedule_diff(before: Schedule, after: Schedule) -> ScheduleDiff:
    """Compute added, removed, and changed active bookings keyed by booking.id."""
    before_map = {e.booking.id: e for e in before.active_entries()}
    after_map = {e.booking.id: e for e in after.active_entries()}

    added = [after_map[bid] for bid in sorted(after_map.keys() - before_map.keys())]
    removed = [before_map[bid] for bid in sorted(before_map.keys() - after_map.keys())]
    changed: list[BookingChange] = []

    for bid in sorted(before_map.keys() & after_map.keys()):
        b_entry = before_map[bid]
        a_entry = after_map[bid]
        helper_changed = b_entry.booking.helper_id != a_entry.booking.helper_id
        time_changed = (
            b_entry.booking.start != a_entry.booking.start
            or b_entry.booking.end != a_entry.booking.end
        )
        if helper_changed or time_changed:
            changed.append(
                BookingChange(
                    booking_id=bid,
                    before=b_entry,
                    after=a_entry,
                    helper_changed=helper_changed,
                    time_changed=time_changed,
                )
            )

    return ScheduleDiff(added=added, removed=removed, changed=changed)


def churn(
    before: Schedule,
    after: Schedule,
    affected_booking_ids: set[str] | frozenset[str] | list[str],
) -> int:
    """Count bookings NOT in affected_booking_ids whose helper or time changed."""
    affected = set(affected_booking_ids)
    diff = schedule_diff(before, after)
    return sum(1 for change in diff.changed if change.booking_id not in affected)
