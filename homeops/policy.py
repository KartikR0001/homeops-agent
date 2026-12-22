"""Deterministic human-approval gate rules for HomeOps Agent.

Pure functions only: no database access, no LLM calls, no I/O.
Rules mirror DOMAIN_RULES.md exactly (never delegated to LLM judgment).
"""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum

from homeops.constraints import (
    ACTIVE_BOOKING_STATUSES,
    Schedule,
    ScheduledBooking,
    schedule_diff,
)
from homeops.models import AssignmentHistory

TIME_SHIFT_APPROVAL_THRESHOLD = timedelta(hours=2)


class ApprovalReason(StrEnum):
    """Rule codes requiring human approval before applying a schedule change."""

    HELPER_MOVED_HOUSEHOLD = "HELPER_MOVED_HOUSEHOLD"
    TIME_SHIFT_OVER_2H = "TIME_SHIFT_OVER_2H"
    NEW_HELPER_FOR_HOUSEHOLD = "NEW_HELPER_FOR_HOUSEHOLD"
    TASK_DROPPED = "TASK_DROPPED"


_CANONICAL_ORDER: tuple[ApprovalReason, ...] = (
    ApprovalReason.HELPER_MOVED_HOUSEHOLD,
    ApprovalReason.TIME_SHIFT_OVER_2H,
    ApprovalReason.NEW_HELPER_FOR_HOUSEHOLD,
    ApprovalReason.TASK_DROPPED,
)


def _active_or_none(entry: ScheduledBooking | None) -> ScheduledBooking | None:
    if entry is None or entry.booking.status not in ACTIVE_BOOKING_STATUSES:
        return None
    return entry


def _history_counts(history: list[AssignmentHistory]) -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = {}
    for item in history:
        key = (item.household_id, item.helper_id)
        counts[key] = counts.get(key, 0) + item.times_served
    return counts


def approval_reasons(
    before_booking: ScheduledBooking | None,
    after_booking: ScheduledBooking | None,
    history: list[AssignmentHistory],
) -> list[ApprovalReason]:
    """Return all approval rule codes triggered by transitioning before_booking -> after_booking.

    Rules (from DOMAIN_RULES.md):
    - HELPER_MOVED_HOUSEHOLD: a helper moves to a different household than originally planned.
    - TIME_SHIFT_OVER_2H: a booking's start time shifts by strictly more than 2 hours.
    - NEW_HELPER_FOR_HOUSEHOLD: a household gets a helper it has never had before.
    - TASK_DROPPED: a planned task is dropped/cancelled without a replacement.
    """
    before_active = _active_or_none(before_booking)
    after_active = _active_or_none(after_booking)

    if before_active is None and after_active is None:
        return []
    if before_active is not None and after_active is None:
        return [ApprovalReason.TASK_DROPPED]

    assert after_active is not None
    reasons: list[ApprovalReason] = []
    before_task = before_active.resolved_task() if before_active is not None else None
    after_task = after_active.resolved_task()

    if (
        before_active is not None
        and before_task is not None
        and after_task is not None
        and before_active.booking.helper_id == after_active.booking.helper_id
        and before_task.household_id != after_task.household_id
    ):
        reasons.append(ApprovalReason.HELPER_MOVED_HOUSEHOLD)

    if (
        before_active is not None
        and abs(after_active.booking.start - before_active.booking.start)
        > TIME_SHIFT_APPROVAL_THRESHOLD
    ):
        reasons.append(ApprovalReason.TIME_SHIFT_OVER_2H)

    if after_task is not None:
        same_helper_same_home = (
            before_active is not None
            and before_task is not None
            and before_active.booking.helper_id == after_active.booking.helper_id
            and before_task.household_id == after_task.household_id
        )
        if not same_helper_same_home:
            counts = _history_counts(history)
            if counts.get((after_task.household_id, after_active.booking.helper_id), 0) <= 0:
                reasons.append(ApprovalReason.NEW_HELPER_FOR_HOUSEHOLD)

    return reasons


def schedule_approval_reasons(
    before: Schedule,
    after: Schedule,
    history: list[AssignmentHistory],
) -> list[ApprovalReason]:
    """Evaluate all approval gate rules across a full before -> after schedule transition."""
    diff = schedule_diff(before, after)
    found: set[ApprovalReason] = set()

    for change in diff.changed:
        found.update(approval_reasons(change.before, change.after, history))

    added_by_task: dict[str, list[ScheduledBooking]] = {}
    for entry in diff.added:
        added_by_task.setdefault(entry.booking.task_id, []).append(entry)

    paired_added_ids: set[str] = set()
    for removed in diff.removed:
        replacements = added_by_task.get(removed.booking.task_id)
        if replacements:
            replacement = replacements.pop(0)
            paired_added_ids.add(replacement.booking.id)
            found.update(approval_reasons(removed, replacement, history))
        else:
            found.update(approval_reasons(removed, None, history))

    for added in diff.added:
        if added.booking.id not in paired_added_ids:
            found.update(approval_reasons(None, added, history))

    # Cross-booking helper move: a helper lost a booking at one home and gained one at another.
    lost_homes_by_helper: dict[str, set[str]] = {}
    gained_homes_by_helper: dict[str, set[str]] = {}

    for removed in diff.removed:
        task = removed.resolved_task()
        if task is not None:
            lost_homes_by_helper.setdefault(removed.booking.helper_id, set()).add(task.household_id)
    for added in diff.added:
        task = added.resolved_task()
        if task is not None:
            gained_homes_by_helper.setdefault(added.booking.helper_id, set()).add(task.household_id)
    for change in diff.changed:
        if change.helper_changed:
            b_task = change.before.resolved_task()
            a_task = change.after.resolved_task()
            if b_task is not None:
                lost_homes_by_helper.setdefault(change.before.booking.helper_id, set()).add(
                    b_task.household_id
                )
            if a_task is not None:
                gained_homes_by_helper.setdefault(change.after.booking.helper_id, set()).add(
                    a_task.household_id
                )

    for helper_id, lost_homes in lost_homes_by_helper.items():
        gained_homes = gained_homes_by_helper.get(helper_id, set())
        if any(g not in lost_homes for g in gained_homes):
            found.add(ApprovalReason.HELPER_MOVED_HOUSEHOLD)

    return [code for code in _CANONICAL_ORDER if code in found]
