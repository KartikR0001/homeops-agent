"""End-to-end rules-only baseline pipeline returning AgentResult."""

from __future__ import annotations

from datetime import date, datetime, time

from homeops.baseline.assigner import assign_tasks
from homeops.baseline.parser import parse_request
from homeops.catalog import TaskCatalog, load_catalog
from homeops.constraints import Schedule, ScheduledBooking, WorldState
from homeops.models import (
    AgentOutcome,
    AgentResult,
    ApprovalRequest,
    ApprovalStatus,
    Booking,
    BookingStatus,
    Language,
    OutboxMessage,
    Task,
)
from homeops.policy import approval_reasons
from homeops.time_rules import IST, WindowTooShortError, expand_intent


def run_baseline(
    request_text: str,
    world: WorldState,
    week_start: date,
    *,
    household_id: str | None = None,
    existing_schedule: Schedule | None = None,
    catalog: TaskCatalog | None = None,
    source_request_id: str = "REQ_BASELINE",
    trace_id: str = "baseline-trace",
) -> AgentResult:
    """Run the rules-only parser -> time expansion -> greedy assigner -> policy gate."""
    target_household_id = household_id or (world.households[0].id if world.households else "HH1")
    task_catalog = catalog if catalog is not None else load_catalog()

    parsed = parse_request(request_text)
    if parsed.outcome == AgentOutcome.REFUSE:
        return AgentResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason=parsed.refusal_reason,
            trace_id=trace_id,
        )

    tasks: list[Task] = []
    try:
        for idx, intent in enumerate(parsed.intents, start=1):
            expanded = expand_intent(
                intent,
                week_start,
                task_catalog,
                household_id=target_household_id,
                source_request_id=source_request_id,
                task_id_prefix=f"T_BASE_{idx}",
            )
            tasks.extend(expanded)
    except WindowTooShortError as exc:
        return AgentResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason=str(exc),
            trace_id=trace_id,
        )

    assigned = assign_tasks(tasks, world, existing_schedule=existing_schedule)
    if assigned.outcome == AgentOutcome.REFUSE:
        return AgentResult(
            outcome=AgentOutcome.REFUSE,
            tasks=tasks,
            refusal_reason=assigned.refusal_reason,
            trace_id=trace_id,
        )

    task_by_id = {t.id: t for t in tasks}
    helper_by_id = world.helper_map()
    final_bookings: list[Booking] = []
    approvals: list[ApprovalRequest] = []

    for idx, booking in enumerate(assigned.bookings, start=1):
        task = task_by_id[booking.task_id]
        entry = ScheduledBooking(booking=booking, task=task)
        reasons = approval_reasons(None, entry, world.history)
        if reasons:
            pending = booking.model_copy(update={"status": BookingStatus.PENDING_APPROVAL})
            final_bookings.append(pending)
            helper_name = (
                helper_by_id[booking.helper_id].name
                if booking.helper_id in helper_by_id
                else booking.helper_id
            )
            approvals.append(
                ApprovalRequest(
                    id=f"APR_BASE_{idx}",
                    change_summary=(
                        f"Assign {helper_name} ({booking.helper_id}) to {task.type.value} "
                        f"on {booking.start.strftime('%a %H:%M')}-{booking.end.strftime('%H:%M')}"
                    ),
                    reasons=[r.value for r in reasons],
                    status=ApprovalStatus.PENDING,
                    proposed_bookings=[pending],
                )
            )
        else:
            final_bookings.append(booking)

    summary_lines = [
        f"{b.start.strftime('%a %H:%M')}-{b.end.strftime('%H:%M')} "
        f"{task_by_id[b.task_id].type.value} ({helper_by_id[b.helper_id].name})"
        for b in final_bookings
    ]
    outbox_msg = OutboxMessage(
        id=f"MSG_{source_request_id}",
        household_id=target_household_id,
        text="Scheduled: " + "; ".join(summary_lines),
        language=Language.EN,
        created_at=datetime.combine(week_start, time(8, 0), tzinfo=IST),
        related_booking_ids=[b.id for b in final_bookings],
    )

    return AgentResult(
        outcome=AgentOutcome.ASSIGN,
        tasks=tasks,
        bookings=final_bookings,
        approvals=approvals,
        messages=[outbox_msg],
        trace_id=trace_id,
    )
