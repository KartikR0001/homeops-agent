"""Pydantic-typed tools for helper discovery and household history lookup.

Tools check skills, area, working hours, and COMMITTED bookings only (not the
in-flight plan being built in this run). All validity checks delegate to
homeops.constraints.validate_schedule() so there is one source of truth.
"""

from __future__ import annotations

from datetime import timedelta

from pydantic import BaseModel, Field, model_validator

from homeops.constraints import Schedule, ScheduledBooking, WorldState, validate_schedule
from homeops.models import Area, AwareDatetime, Booking, BookingStatus, Task

SLOT_STEP = timedelta(minutes=30)


class TimeSlot(BaseModel):
    """A candidate booking slot inside a task window."""

    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _validate_order(self) -> TimeSlot:
        if self.end <= self.start:
            raise ValueError("slot end must be after start")
        return self


class FindAvailableHelpersInput(BaseModel):
    """Input schema for find_available_helpers."""

    task_id: str = Field(min_length=1)


class HelperCandidate(BaseModel):
    """A helper eligible for a task against committed bookings only."""

    helper_id: str
    name: str
    free_slots: list[TimeSlot] = Field(default_factory=list)
    served_household_before: bool
    booked_minutes_this_week: float = Field(ge=0.0)
    daily_cap_minutes: int = Field(gt=0)


class FindAvailableHelpersOutput(BaseModel):
    """Output schema for find_available_helpers."""

    task_id: str
    candidates: list[HelperCandidate] = Field(default_factory=list)


class GetHouseholdHistoryInput(BaseModel):
    """Input schema for get_household_history."""

    household_id: str = Field(min_length=1)


class HelperHistoryItem(BaseModel):
    """Past service count for one helper at a household."""

    helper_id: str
    helper_name: str
    times_served: int = Field(ge=0)


class GetHouseholdHistoryOutput(BaseModel):
    """Output schema for get_household_history."""

    household_id: str
    area: Area | None = None
    history: list[HelperHistoryItem] = Field(default_factory=list)


def _booked_minutes_by_helper(
    world: WorldState,
    committed_schedule: Schedule,
) -> dict[str, float]:
    totals: dict[str, float] = {h.id: 0.0 for h in world.helpers}
    for entry in committed_schedule.active_entries():
        hid = entry.booking.helper_id
        if hid in totals:
            totals[hid] += (entry.booking.end - entry.booking.start).total_seconds() / 60.0
    return totals


def find_available_helpers(
    tool_input: FindAvailableHelpersInput,
    *,
    world: WorldState,
    tasks: list[Task],
    committed_schedule: Schedule | None = None,
    max_slots_per_helper: int = 8,
) -> FindAvailableHelpersOutput:
    """Return helpers with free 30-min slots inside task's window against COMMITTED bookings only.

    Note: deliberately ignores other tasks in the in-flight plan being assembled by
    the LLM; intra-plan double-bookings/travel/cap violations must be caught by
    homeops.constraints.validate_schedule() in the validator loop.
    """
    task_map = {t.id: t for t in tasks}
    task = task_map.get(tool_input.task_id)
    if task is None:
        return FindAvailableHelpersOutput(task_id=tool_input.task_id, candidates=[])

    committed = committed_schedule if committed_schedule is not None else Schedule()
    committed_entries = list(committed.entries)
    history_map = world.history_map()
    booked_map = _booked_minutes_by_helper(world, committed)
    duration = timedelta(minutes=task.duration_min)

    candidates: list[HelperCandidate] = []
    for helper in world.helpers:
        free_slots: list[TimeSlot] = []
        cursor = task.window_start
        while cursor + duration <= task.window_end:
            trial_booking = Booking(
                id=f"__PROBE_{task.id}_{helper.id}",
                task_id=task.id,
                helper_id=helper.id,
                start=cursor,
                end=cursor + duration,
                status=BookingStatus.PLANNED,
            )
            trial_sched = Schedule(
                entries=[*committed_entries, ScheduledBooking(booking=trial_booking, task=task)]
            )
            if not validate_schedule(world, trial_sched):
                free_slots.append(TimeSlot(start=cursor, end=cursor + duration))
                if len(free_slots) >= max_slots_per_helper:
                    break
            cursor += SLOT_STEP

        if free_slots:
            candidates.append(
                HelperCandidate(
                    helper_id=helper.id,
                    name=helper.name,
                    free_slots=free_slots,
                    served_household_before=history_map.get((task.household_id, helper.id), 0) > 0,
                    booked_minutes_this_week=round(booked_map.get(helper.id, 0.0), 1),
                    daily_cap_minutes=helper.daily_cap_minutes,
                )
            )

    return FindAvailableHelpersOutput(task_id=task.id, candidates=candidates)


def get_household_history(
    tool_input: GetHouseholdHistoryInput,
    *,
    world: WorldState,
) -> GetHouseholdHistoryOutput:
    """Return past helper service counts for a household."""
    households = world.household_map()
    helpers = world.helper_map()
    hh = households.get(tool_input.household_id)
    history_map = world.history_map()

    items: list[HelperHistoryItem] = []
    for (hh_id, helper_id), count in sorted(
        history_map.items(),
        key=lambda kv: (-kv[1], kv[0][1]),
    ):
        if hh_id == tool_input.household_id and count > 0:
            helper_name = helpers[helper_id].name if helper_id in helpers else helper_id
            items.append(
                HelperHistoryItem(
                    helper_id=helper_id,
                    helper_name=helper_name,
                    times_served=count,
                )
            )

    return GetHouseholdHistoryOutput(
        household_id=tool_input.household_id,
        area=hh.area if hh is not None else None,
        history=items,
    )
