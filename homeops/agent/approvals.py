"""Human-in-the-loop approval gate application and approve/reject handlers.

Uses homeops.policy.approval_reasons() to flag risky bookings and re-validates
against homeops.constraints.validate_schedule() before committing approve/reject.
"""

from __future__ import annotations

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from homeops.constraints import (
    Schedule,
    ScheduledBooking,
    Violation,
    WorldState,
    validate_schedule,
)
from homeops.db import (
    ApprovalRequestRow,
    AssignmentHistoryRow,
    BookingRow,
    HelperRow,
    HouseholdRow,
    TaskRow,
)
from homeops.models import (
    ApprovalRequest,
    ApprovalStatus,
    Booking,
    BookingStatus,
    Task,
)
from homeops.policy import approval_reasons
from homeops.time_rules import IST


class ApprovalDecision(BaseModel):
    """Outcome of approving or rejecting a pending ApprovalRequest."""

    request_id: str
    status: ApprovalStatus
    committed: bool
    violations: list[Violation] = Field(default_factory=list)
    message: str = ""


def apply_approval_gate(
    bookings: list[Booking],
    tasks: list[Task],
    world: WorldState,
    *,
    before_entries: dict[str, ScheduledBooking] | None = None,
    id_prefix: str = "APR",
) -> tuple[list[Booking], list[ApprovalRequest]]:
    """Run policy.approval_reasons() on each new/changed booking.

    Any booking triggering an approval rule is marked `pending_approval` and paired
    with a pending `ApprovalRequest`.
    """
    task_map = {t.id: t for t in tasks}
    helper_map = world.helper_map()
    before_map = before_entries or {}

    gated_bookings: list[Booking] = []
    approvals: list[ApprovalRequest] = []

    for idx, booking in enumerate(bookings, start=1):
        task = task_map.get(booking.task_id)
        after_entry = ScheduledBooking(booking=booking, task=task)
        before_entry = before_map.get(booking.id)
        reasons = approval_reasons(before_entry, after_entry, world.history)

        if reasons:
            pending = booking.model_copy(update={"status": BookingStatus.PENDING_APPROVAL})
            gated_bookings.append(pending)
            helper_name = (
                helper_map[booking.helper_id].name
                if booking.helper_id in helper_map
                else booking.helper_id
            )
            task_label = task.type.value if task is not None else booking.task_id
            s_ist = booking.start.astimezone(IST)
            e_ist = booking.end.astimezone(IST)
            approvals.append(
                ApprovalRequest(
                    id=f"{id_prefix}_{idx}",
                    change_summary=(
                        f"Assign {helper_name} ({booking.helper_id}) to {task_label} "
                        f"on {s_ist.strftime('%a %H:%M')}-{e_ist.strftime('%H:%M')}"
                    ),
                    reasons=[r.value for r in reasons],
                    status=ApprovalStatus.PENDING,
                    proposed_bookings=[pending],
                )
            )
        else:
            gated_bookings.append(booking)

    return gated_bookings, approvals


def _load_world_and_schedule(session: Session) -> tuple[WorldState, Schedule]:
    helpers = [r.to_model() for r in session.scalars(select(HelperRow)).all()]
    households = [r.to_model() for r in session.scalars(select(HouseholdRow)).all()]
    history = [r.to_model() for r in session.scalars(select(AssignmentHistoryRow)).all()]
    tasks = [r.to_model() for r in session.scalars(select(TaskRow)).all()]
    bookings = [r.to_model() for r in session.scalars(select(BookingRow)).all()]
    world = WorldState(helpers=helpers, households=households, history=history)
    schedule = Schedule.from_bookings_and_tasks(bookings, tasks)
    return world, schedule


def approve(session: Session, request_id: str) -> ApprovalDecision:
    """Re-validate a pending ApprovalRequest against current DB state and commit if valid."""
    row = session.get(ApprovalRequestRow, request_id)
    if row is None:
        raise ValueError(f"ApprovalRequest {request_id!r} not found")
    approval = row.to_model()
    if approval.status != ApprovalStatus.PENDING:
        raise ValueError(f"ApprovalRequest {request_id!r} is already {approval.status.value}")

    world, current_schedule = _load_world_and_schedule(session)
    proposed_ids = {b.id for b in approval.proposed_bookings}

    # Build candidate schedule with proposed bookings promoted to PLANNED.
    task_map = {e.task.id: e.task for e in current_schedule.entries if e.task is not None}
    for task_row in session.scalars(select(TaskRow)).all():
        t_model = task_row.to_model()
        task_map.setdefault(t_model.id, t_model)

    other_entries = [e for e in current_schedule.entries if e.booking.id not in proposed_ids]
    promoted_entries = [
        ScheduledBooking(
            booking=b.model_copy(update={"status": BookingStatus.PLANNED}),
            task=task_map.get(b.task_id),
        )
        for b in approval.proposed_bookings
    ]
    violations = validate_schedule(world, Schedule(entries=[*other_entries, *promoted_entries]))
    if violations:
        return ApprovalDecision(
            request_id=request_id,
            status=ApprovalStatus.PENDING,
            committed=False,
            violations=violations,
            message="Approval blocked: re-validation failed against current schedule",
        )

    for b in approval.proposed_bookings:
        b_row = session.get(BookingRow, b.id)
        if b_row is not None:
            b_row.status = BookingStatus.PLANNED.value
        else:
            session.add(
                BookingRow.from_model(b.model_copy(update={"status": BookingStatus.PLANNED}))
            )
    row.status = ApprovalStatus.APPROVED.value
    session.commit()

    return ApprovalDecision(
        request_id=request_id,
        status=ApprovalStatus.APPROVED,
        committed=True,
        message="Approved and promoted bookings to planned",
    )


def reject(session: Session, request_id: str) -> ApprovalDecision:
    """Reject a pending ApprovalRequest, cancel its pending bookings, and re-validate."""
    row = session.get(ApprovalRequestRow, request_id)
    if row is None:
        raise ValueError(f"ApprovalRequest {request_id!r} not found")
    approval = row.to_model()
    if approval.status != ApprovalStatus.PENDING:
        raise ValueError(f"ApprovalRequest {request_id!r} is already {approval.status.value}")

    world, current_schedule = _load_world_and_schedule(session)
    proposed_ids = {b.id for b in approval.proposed_bookings}

    remaining_entries = [
        ScheduledBooking(
            booking=e.booking.model_copy(update={"status": BookingStatus.CANCELLED}),
            task=e.task,
        )
        if e.booking.id in proposed_ids
        else e
        for e in current_schedule.entries
    ]
    violations = validate_schedule(world, Schedule(entries=remaining_entries))
    if violations:
        return ApprovalDecision(
            request_id=request_id,
            status=ApprovalStatus.PENDING,
            committed=False,
            violations=violations,
            message="Rejection blocked: remaining schedule failed re-validation",
        )

    for b in approval.proposed_bookings:
        b_row = session.get(BookingRow, b.id)
        if b_row is not None:
            b_row.status = BookingStatus.CANCELLED.value
    row.status = ApprovalStatus.REJECTED.value
    session.commit()

    return ApprovalDecision(
        request_id=request_id,
        status=ApprovalStatus.REJECTED,
        committed=True,
        message="Rejected and cancelled pending bookings",
    )
