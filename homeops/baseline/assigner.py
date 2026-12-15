"""Greedy baseline task assigner.

Strictly delegates all feasibility checks to homeops.constraints.validate_schedule
with zero duplicated constraint logic.
"""

from __future__ import annotations

from datetime import timedelta

from pydantic import BaseModel, Field

from homeops.constraints import Schedule, ScheduledBooking, WorldState, validate_schedule
from homeops.models import AgentOutcome, Booking, BookingStatus, Task

SLOT_STEP = timedelta(minutes=30)


class AssignmentResult(BaseModel):
    """Output of the greedy baseline assigner."""

    outcome: AgentOutcome
    bookings: list[Booking] = Field(default_factory=list)
    failed_task_ids: list[str] = Field(default_factory=list)
    refusal_reason: str | None = None


def assign_tasks(
    tasks: list[Task],
    world: WorldState,
    existing_schedule: Schedule | None = None,
    *,
    booking_id_prefix: str = "B_BASE",
) -> AssignmentResult:
    """Greedily assign each task to the first valid helper and 30-min slot.

    Ordering:
    - Tasks sorted by earliest window_start (then window_end, id).
    - Candidate helpers ordered by: served this household before, then lowest
      booked minutes so far, then helper id.
    - Start times tried in 30-min steps inside [task.window_start, task.window_end].
    - Feasibility decided solely by homeops.constraints.validate_schedule().
    """
    current_entries: list[ScheduledBooking] = (
        list(existing_schedule.entries) if existing_schedule is not None else []
    )
    history_map = world.history_map()

    booked_minutes: dict[str, float] = {h.id: 0.0 for h in world.helpers}
    if existing_schedule is not None:
        for entry in existing_schedule.active_entries():
            hid = entry.booking.helper_id
            if hid in booked_minutes:
                booked_minutes[hid] += (
                    entry.booking.end - entry.booking.start
                ).total_seconds() / 60.0

    ordered_tasks = sorted(tasks, key=lambda t: (t.window_start, t.window_end, t.id))
    new_bookings: list[Booking] = []
    failed_task_ids: list[str] = []

    for idx, task in enumerate(ordered_tasks, start=1):
        candidates = sorted(
            world.helpers,
            key=lambda h: (
                0 if history_map.get((task.household_id, h.id), 0) > 0 else 1,
                booked_minutes.get(h.id, 0.0),
                h.id,
            ),
        )
        duration = timedelta(minutes=task.duration_min)
        booking_id = f"{booking_id_prefix}_{idx}"
        assigned_entry: ScheduledBooking | None = None

        for helper in candidates:
            cursor = task.window_start
            while cursor + duration <= task.window_end:
                proposal = Booking(
                    id=booking_id,
                    task_id=task.id,
                    helper_id=helper.id,
                    start=cursor,
                    end=cursor + duration,
                    status=BookingStatus.PLANNED,
                )
                entry = ScheduledBooking(booking=proposal, task=task)
                trial_schedule = Schedule(entries=[*current_entries, entry])
                if not validate_schedule(world, trial_schedule):
                    assigned_entry = entry
                    break
                cursor += SLOT_STEP
            if assigned_entry is not None:
                break

        if assigned_entry is None:
            failed_task_ids.append(task.id)
        else:
            current_entries.append(assigned_entry)
            new_bookings.append(assigned_entry.booking)
            booked_minutes[assigned_entry.booking.helper_id] += float(task.duration_min)

    if failed_task_ids:
        return AssignmentResult(
            outcome=AgentOutcome.REFUSE,
            bookings=[],
            failed_task_ids=failed_task_ids,
            refusal_reason=(
                f"NO_FEASIBLE_HELPER: no valid helper/slot found for task(s) "
                f"{', '.join(failed_task_ids)}"
            ),
        )

    return AssignmentResult(outcome=AgentOutcome.ASSIGN, bookings=new_bookings)
