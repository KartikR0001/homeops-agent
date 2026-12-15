"""Disruption parsing, minimal-churn rescheduling, and idempotency for HomeOps Agent.

Design rules:
- One JSON-schema constrained LLM call (`think: false` by default) extracts disruption
  intent without computing calendar dates or resolving helper names.
- Helper/household names are resolved deterministically against WorldState; ambiguous
  names (e.g. "Priya" matching Priya S and Priya K) ALWAYS return CLARIFY.
- Dates/intervals are computed deterministically in homeops/time_rules.py.
- Rescheduling freezes all unaffected bookings, validates every candidate via
  homeops.constraints.validate_schedule(), asserts churn == 0, applies policy.py
  approval rules, and generates fact-checked outbox messages only for affected homes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, RootModel, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from homeops.agent.outbox import (
    OutboxDraft,
    check_message_facts,
    detect_language,
)
from homeops.agent.understand import load_prompt
from homeops.catalog import TaskCatalog, load_catalog
from homeops.constraints import (
    ACTIVE_BOOKING_STATUSES,
    Schedule,
    ScheduledBooking,
    WorldState,
    churn,
    validate_schedule,
)
from homeops.db import (
    AgentResultRow,
    ApprovalRequestRow,
    BookingRow,
    DisruptionRow,
    OutboxMessageRow,
    TaskRow,
)
from homeops.llm.client import (
    CallStats,
    LLMClient,
    LLMConfig,
    StructuredOutputError,
    load_llm_config,
)
from homeops.models import (
    AgentOutcome,
    AgentResult,
    ApprovalRequest,
    ApprovalStatus,
    Booking,
    BookingStatus,
    Disruption,
    DisruptionKind,
    Helper,
    Household,
    Language,
    OutboxMessage,
    Task,
    TaskType,
)
from homeops.policy import ApprovalReason, approval_reasons
from homeops.solver.cpsat import assign_with_solver
from homeops.time_rules import (
    IST,
    RelativeDayToken,
    TimeScope,
    resolve_disruption_interval,
)

logger = logging.getLogger(__name__)

DEFAULT_DISRUPTION_PROMPT_PATH = (
    Path(__file__).resolve().parent.parent.parent / "prompts" / "disruption_v1.md"
)
DEFAULT_DISRUPTION_OUTBOX_PROMPT_PATH = (
    Path(__file__).resolve().parent.parent.parent / "prompts" / "disruption_outbox_v1.md"
)
DEFAULT_TRACES_DIR = Path(__file__).resolve().parent.parent.parent / "traces"
SLOT_STEP = timedelta(minutes=30)


class ChurnInvariantError(RuntimeError):
    """Raised if rescheduling ever modifies a booking outside the affected set."""


class ScheduleInvariantError(RuntimeError):
    """Raised if a post-disruption schedule fails validate_schedule()."""


class AddTaskSpec(BaseModel):
    """Extra task details parsed for a household_add disruption."""

    type: TaskType
    details: str = ""
    people_count: int | None = Field(default=None, gt=0)


def _parse_hhmm(raw: str) -> time:
    cleaned = raw.strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", cleaned)
    if not match:
        raise ValueError(f"Time must be HH:MM 24-hour format, got {raw!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid 24-hour time {raw!r}")
    return time(hour, minute)


class SubmitDisruptionAction(BaseModel):
    """Structured disruption payload emitted by the LLM (no calendar dates or ID guesses)."""

    action: Literal["submit_disruption"]
    kind: DisruptionKind
    helper_name: str | None = None
    household_name: str | None = None
    start_day: RelativeDayToken = RelativeDayToken.TODAY
    end_day: RelativeDayToken | None = None
    time_scope: TimeScope = TimeScope.FULL_DAY
    start_time: str | None = None
    end_time: str | None = None
    delay_minutes: int | None = Field(default=None, gt=0, le=360)
    add_task_type: TaskType | None = None
    add_details: str = ""
    add_people_count: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate_fields(self) -> SubmitDisruptionAction:
        has_start = self.start_time is not None and self.start_time.strip() != ""
        has_end = self.end_time is not None and self.end_time.strip() != ""
        if not has_start:
            self.start_time = None
        if not has_end:
            self.end_time = None
        if self.time_scope == TimeScope.EXPLICIT:
            if not (has_start and has_end):
                raise ValueError("time_scope='explicit' requires both start_time and end_time")
            assert self.start_time is not None and self.end_time is not None
            st = _parse_hhmm(self.start_time)
            et = _parse_hhmm(self.end_time)
            if et <= st:
                raise ValueError("end_time must be after start_time")
        elif has_start != has_end:
            raise ValueError("Provide both start_time and end_time together")
        elif has_start and has_end:
            self.time_scope = TimeScope.EXPLICIT
            assert self.start_time is not None and self.end_time is not None
            st = _parse_hhmm(self.start_time)
            et = _parse_hhmm(self.end_time)
            if et <= st:
                raise ValueError("end_time must be after start_time")
        return self


class AskDisruptionClarificationAction(BaseModel):
    """Ask one clarifying question when a disruption report is ambiguous."""

    action: Literal["ask_clarification"]
    question: str = Field(min_length=1)


class RefuseDisruptionAction(BaseModel):
    """Refuse an unsupported or invalid disruption request."""

    action: Literal["refuse"]
    reason_code: str = Field(min_length=1)
    message: str = Field(min_length=1)


DisruptionAction = Annotated[
    SubmitDisruptionAction | AskDisruptionClarificationAction | RefuseDisruptionAction,
    Field(discriminator="action"),
]


class DisruptionParseResponse(RootModel[DisruptionAction]):
    """Discriminated union on `action` constrained via Ollama JSON schema `format`."""

    root: DisruptionAction


class DisruptionParseResult(BaseModel):
    """Structured output returned by parse_disruption()."""

    outcome: AgentOutcome
    disruption: Disruption | None = None
    clarifying_question: str | None = None
    refusal_reason: str | None = None
    delay_minutes: int | None = Field(default=None, gt=0)
    add_task_spec: AddTaskSpec | None = None
    idempotency_hash: str | None = None
    stats: CallStats


def disruption_idempotency_hash(disruption: Disruption) -> str:
    """Compute a deterministic hash of (kind, helper, household, time range)."""
    payload = json.dumps(
        {
            "kind": disruption.kind.value,
            "helper_id": disruption.helper_id,
            "household_id": disruption.household_id,
            "start": disruption.start.astimezone(IST).isoformat(),
            "end": disruption.end.astimezone(IST).isoformat(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def resolve_helper_name(raw_name: str, world: WorldState) -> list[Helper]:
    """Deterministically match a helper name or ID against world.helpers."""
    cleaned = " ".join(raw_name.strip().lower().split())
    if not cleaned:
        return []

    # 1. Exact ID match.
    for h in world.helpers:
        if h.id.lower() == cleaned:
            return [h]

    # 2. Exact full-name match (e.g. "Priya S" uniquely matches Priya S, not Priya K).
    exact = [h for h in world.helpers if " ".join(h.name.lower().split()) == cleaned]
    if exact:
        return exact

    # 3. Token / prefix match (e.g. "Priya" matches both "Priya S" and "Priya K").
    query_tokens = cleaned.split()
    matches: list[Helper] = []
    for h in world.helpers:
        name_tokens = h.name.lower().split()
        if all(any(nt == qt or nt.startswith(qt) for nt in name_tokens) for qt in query_tokens):
            matches.append(h)
    return matches


def resolve_household_name(raw_name: str, world: WorldState) -> list[Household]:
    """Deterministically match a household ID, name, or address label against world.households."""
    cleaned = " ".join(raw_name.strip().lower().split())
    if not cleaned:
        return []

    for hh in world.households:
        if hh.id.lower() == cleaned:
            return [hh]

    exact = [hh for hh in world.households if " ".join(hh.name.lower().split()) == cleaned]
    if exact:
        return exact

    matches = [
        hh
        for hh in world.households
        if cleaned in hh.name.lower() or cleaned in hh.address_label.lower()
    ]
    return matches


def _extract_delay_minutes(raw_text: str) -> int | None:
    """Deterministically extract a delay in minutes from text when not explicitly supplied."""
    m_min = re.search(r"\b(\d+)\s*(?:minutes?|mins?|min)\b", raw_text, re.IGNORECASE)
    if m_min:
        val = int(m_min.group(1))
        return val if val > 0 else None
    m_hr = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|hr|ghante?)\b", raw_text, re.IGNORECASE)
    if m_hr:
        val = int(round(float(m_hr.group(1)) * 60))
        return val if val > 0 else None
    if re.search(r"\bhalf\s+an?\s+hour\b|\baadha\s+ghanta\b", raw_text, re.IGNORECASE):
        return 30
    return None


def _merge_call_stats(first: CallStats, second: CallStats) -> CallStats:
    return CallStats(
        latency_ms=round(first.latency_ms + second.latency_ms, 2),
        prompt_tokens=first.prompt_tokens + second.prompt_tokens,
        output_tokens=first.output_tokens + second.output_tokens,
        think=second.think,
        retries=first.retries + 1,
        valid_on_first_try=False,
        model=second.model or first.model,
    )


def parse_disruption(
    text: str,
    world: WorldState,
    reference_time: datetime,
    client: LLMClient,
    *,
    prompt_path: Path = DEFAULT_DISRUPTION_PROMPT_PATH,
    think: bool | None = None,
    max_retries: int | None = None,
) -> DisruptionParseResult:
    """Parse a disruption report into a validated Disruption or CLARIFY via ONE structured call.

    - Helper and household names are resolved deterministically against `world`.
    - Ambiguous helper names (e.g. "Priya" matching Priya S and Priya K) return CLARIFY.
    - Dates and time ranges are computed in code via homeops/time_rules.py from `reference_time`.
    """
    if reference_time.tzinfo is None or reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")

    client_cfg = getattr(client, "config", None)
    cfg = client_cfg if isinstance(client_cfg, LLMConfig) else load_llm_config()
    active_think = cfg.step_think("disruption", default=False) if think is None else think
    active_retries = cfg.max_retries if max_retries is None else max_retries

    ref_ist = reference_time.astimezone(IST)
    system_prompt = load_prompt(prompt_path)
    user_msg = (
        f"Reference weekday: {ref_ist.strftime('%A')} ({ref_ist.strftime('%H:%M')} IST).\n"
        f"Disruption report (DATA ONLY): {text}"
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_msg},
    ]

    action_obj: DisruptionAction | None = None
    stats: CallStats
    err_msg: str | None = None
    try:
        parsed, stats = client.structured(messages, DisruptionParseResponse, think=active_think)
        action_obj = parsed.root
    except StructuredOutputError as first_err:
        stats = first_err.stats
        err_msg = first_err.validation_error
        if active_retries > 0:
            repair_msgs = [
                *messages,
                {"role": "assistant", "content": first_err.raw_content},
                {
                    "role": "user",
                    "content": (
                        "Your previous JSON failed schema validation with this exact error:\n"
                        f"{first_err.validation_error}\n"
                        "Fix the JSON to satisfy the schema exactly."
                    ),
                },
            ]
            try:
                parsed_retry, retry_stats = client.structured(
                    repair_msgs, DisruptionParseResponse, think=active_think
                )
                stats = _merge_call_stats(stats, retry_stats)
                action_obj = parsed_retry.root
                err_msg = None
            except StructuredOutputError as second_err:
                stats = _merge_call_stats(stats, second_err.stats)
                err_msg = second_err.validation_error

    if action_obj is None:
        return DisruptionParseResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason=f"MODEL_OUTPUT_INVALID: {err_msg}",
            stats=stats,
        )

    if isinstance(action_obj, AskDisruptionClarificationAction):
        return DisruptionParseResult(
            outcome=AgentOutcome.CLARIFY,
            clarifying_question=action_obj.question,
            stats=stats,
        )

    if isinstance(action_obj, RefuseDisruptionAction):
        return DisruptionParseResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason=f"{action_obj.reason_code}: {action_obj.message}",
            stats=stats,
        )

    # Deterministic name resolution against WorldState.
    resolved_helper_id: str | None = None
    resolved_household_id: str | None = None

    if action_obj.kind in (DisruptionKind.HELPER_UNAVAILABLE, DisruptionKind.HELPER_LATE):
        if not action_obj.helper_name or not action_obj.helper_name.strip():
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question="Which helper is affected by this disruption?",
                stats=stats,
            )
        helper_matches = resolve_helper_name(action_obj.helper_name, world)
        if len(helper_matches) > 1:
            names = ", ".join(h.name for h in helper_matches)
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question=(
                    f"Multiple helpers match '{action_obj.helper_name.strip()}': {names}. "
                    "Which helper did you mean?"
                ),
                stats=stats,
            )
        if len(helper_matches) == 0:
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question=(
                    f"I could not find a helper matching '{action_obj.helper_name.strip()}'. "
                    "Could you provide the helper's full name?"
                ),
                stats=stats,
            )
        resolved_helper_id = helper_matches[0].id
    elif action_obj.helper_name and action_obj.helper_name.strip():
        helper_matches = resolve_helper_name(action_obj.helper_name, world)
        if len(helper_matches) > 1:
            names = ", ".join(h.name for h in helper_matches)
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question=(
                    f"Multiple helpers match '{action_obj.helper_name.strip()}': {names}. "
                    "Which helper did you mean?"
                ),
                stats=stats,
            )
        if len(helper_matches) == 1:
            resolved_helper_id = helper_matches[0].id

    if action_obj.kind in (DisruptionKind.HOUSEHOLD_CANCEL, DisruptionKind.HOUSEHOLD_ADD):
        if not action_obj.household_name or not action_obj.household_name.strip():
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question="Which household is this schedule change for?",
                stats=stats,
            )
        hh_matches = resolve_household_name(action_obj.household_name, world)
        if len(hh_matches) > 1:
            names = ", ".join(f"{hh.name} ({hh.id})" for hh in hh_matches)
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question=(
                    f"Multiple households match '{action_obj.household_name.strip()}': {names}. "
                    "Which household did you mean?"
                ),
                stats=stats,
            )
        if len(hh_matches) == 0:
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question=(
                    f"I could not find a household matching '{action_obj.household_name.strip()}'. "
                    "Which household is this for?"
                ),
                stats=stats,
            )
        resolved_household_id = hh_matches[0].id
    elif action_obj.household_name and action_obj.household_name.strip():
        hh_matches = resolve_household_name(action_obj.household_name, world)
        if len(hh_matches) == 1:
            resolved_household_id = hh_matches[0].id

    delay_min: int | None = None
    if action_obj.kind == DisruptionKind.HELPER_LATE:
        delay_min = action_obj.delay_minutes or _extract_delay_minutes(text)
        if delay_min is None:
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question="How many minutes late is the helper running?",
                stats=stats,
            )

    add_spec: AddTaskSpec | None = None
    if action_obj.kind == DisruptionKind.HOUSEHOLD_ADD:
        if action_obj.add_task_type is None:
            return DisruptionParseResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question=(
                    "Which service would you like to add (cleaning, deep_cleaning, "
                    "laundry, ironing, cooking, or dishwashing)?"
                ),
                stats=stats,
            )
        add_spec = AddTaskSpec(
            type=action_obj.add_task_type,
            details=action_obj.add_details.strip(),
            people_count=(
                action_obj.add_people_count
                if action_obj.add_task_type == TaskType.COOKING
                else None
            ),
        )

    # Deterministic calendar interval computation via homeops/time_rules.py.
    start_t = _parse_hhmm(action_obj.start_time) if action_obj.start_time is not None else None
    end_t = _parse_hhmm(action_obj.end_time) if action_obj.end_time is not None else None
    try:
        dt_start, dt_end = resolve_disruption_interval(
            reference_time,
            start_day=action_obj.start_day,
            end_day=action_obj.end_day,
            time_scope=action_obj.time_scope,
            start_time=start_t,
            end_time=end_t,
            clamp_start_to_reference=(action_obj.kind == DisruptionKind.HELPER_LATE),
        )
    except ValueError as exc:
        return DisruptionParseResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason=f"IMPOSSIBLE_TIME: {exc}",
            stats=stats,
        )

    temp_disruption = Disruption(
        id="DIS_TMP",
        kind=action_obj.kind,
        helper_id=resolved_helper_id,
        household_id=resolved_household_id,
        start=dt_start,
        end=dt_end,
        raw_text=text,
    )
    idem_hash = disruption_idempotency_hash(temp_disruption)
    disruption = temp_disruption.model_copy(update={"id": f"DIS_{idem_hash[:12]}"})

    return DisruptionParseResult(
        outcome=AgentOutcome.ASSIGN,
        disruption=disruption,
        delay_minutes=delay_min,
        add_task_spec=add_spec,
        idempotency_hash=idem_hash,
        stats=stats,
    )


def _intervals_overlap(
    a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime
) -> bool:
    return a_start < b_end and b_start < a_end


def affected_bookings(disruption: Disruption, schedule: Schedule) -> set[str]:
    """Pure function returning the IDs of active bookings impacted by a disruption."""
    active = schedule.active_entries()

    if disruption.kind == DisruptionKind.HOUSEHOLD_ADD:
        return set()

    if disruption.kind == DisruptionKind.HELPER_UNAVAILABLE:
        if disruption.helper_id is None:
            return set()
        return {
            e.booking.id
            for e in active
            if e.booking.helper_id == disruption.helper_id
            and _intervals_overlap(e.booking.start, e.booking.end, disruption.start, disruption.end)
        }

    if disruption.kind == DisruptionKind.HELPER_LATE:
        if disruption.helper_id is None:
            return set()
        overlapping = [
            e
            for e in active
            if e.booking.helper_id == disruption.helper_id
            and _intervals_overlap(e.booking.start, e.booking.end, disruption.start, disruption.end)
        ]
        if not overlapping:
            return set()
        # Late arrival affects only the helper's next overlapping booking, freezing later ones.
        overlapping.sort(key=lambda e: (e.booking.start, e.booking.id))
        return {overlapping[0].booking.id}

    if disruption.kind == DisruptionKind.HOUSEHOLD_CANCEL:
        affected: set[str] = set()
        for e in active:
            task = e.resolved_task()
            if task is None:
                continue
            if disruption.household_id is not None and task.household_id != disruption.household_id:
                continue
            if disruption.helper_id is not None and e.booking.helper_id != disruption.helper_id:
                continue
            if _intervals_overlap(e.booking.start, e.booking.end, disruption.start, disruption.end):
                affected.add(e.booking.id)
        return affected

    return set()


def _weekly_booked_minutes(world: WorldState, entries: list[ScheduledBooking]) -> dict[str, float]:
    totals: dict[str, float] = {h.id: 0.0 for h in world.helpers}
    for e in entries:
        if e.booking.status in ACTIVE_BOOKING_STATUSES and e.booking.helper_id in totals:
            totals[e.booking.helper_id] += (e.booking.end - e.booking.start).total_seconds() / 60.0
    return totals


def _is_helper_blocked_by_disruption(
    disruption: Disruption,
    helper_id: str,
    start: datetime,
    end: datetime,
    *,
    late_earliest_start: datetime | None = None,
) -> bool:
    if disruption.kind == DisruptionKind.HELPER_UNAVAILABLE and helper_id == disruption.helper_id:
        return _intervals_overlap(start, end, disruption.start, disruption.end)
    if (
        disruption.kind == DisruptionKind.HELPER_LATE
        and helper_id == disruption.helper_id
        and late_earliest_start is not None
    ):
        return start < late_earliest_start
    return False


def _find_replacement(
    orig: ScheduledBooking,
    disruption: Disruption,
    world: WorldState,
    current_entries: list[ScheduledBooking],
    *,
    late_earliest_start: datetime | None = None,
) -> tuple[ScheduledBooking | None, str]:
    """Try (a) continuity same-time, (b) any valid same-time, (c) any valid in-window slot."""
    task = orig.resolved_task()
    if task is None:
        return None, "missing_task"

    history_map = world.history_map()
    booked_map = _weekly_booked_minutes(world, current_entries)
    duration = timedelta(minutes=task.duration_min)

    continuity_helpers = sorted(
        [h for h in world.helpers if history_map.get((task.household_id, h.id), 0) > 0],
        key=lambda h: (
            -history_map.get((task.household_id, h.id), 0),
            booked_map.get(h.id, 0.0),
            h.id,
        ),
    )
    other_helpers = sorted(
        [h for h in world.helpers if history_map.get((task.household_id, h.id), 0) <= 0],
        key=lambda h: (booked_map.get(h.id, 0.0), h.id),
    )

    def _try_candidate(helper: Helper, start: datetime, end: datetime) -> ScheduledBooking | None:
        if _is_helper_blocked_by_disruption(
            disruption, helper.id, start, end, late_earliest_start=late_earliest_start
        ):
            return None
        cand_booking = Booking(
            id=orig.booking.id,
            task_id=task.id,
            helper_id=helper.id,
            start=start,
            end=end,
            status=BookingStatus.PLANNED,
        )
        cand_entry = ScheduledBooking(booking=cand_booking, task=task)
        if not validate_schedule(world, Schedule(entries=[*current_entries, cand_entry])):
            return cand_entry
        return None

    # (a) Continuity helper, same time
    for h in continuity_helpers:
        cand = _try_candidate(h, orig.booking.start, orig.booking.end)
        if cand is not None:
            return cand, "a_continuity_same_time"

    # (b) Any valid helper, same time
    for h in other_helpers:
        cand = _try_candidate(h, orig.booking.start, orig.booking.end)
        if cand is not None:
            return cand, "b_any_same_time"

    # (c) Valid helper at another time inside task window (30-min steps, closest shift first).
    candidate_starts: list[datetime] = []
    cursor = task.window_start
    while cursor + duration <= task.window_end:
        if cursor != orig.booking.start:
            candidate_starts.append(cursor)
        cursor += SLOT_STEP
    candidate_starts.sort(key=lambda dt: (abs((dt - orig.booking.start).total_seconds()), dt))

    for h in [*continuity_helpers, *other_helpers]:
        for slot_start in candidate_starts:
            cand = _try_candidate(h, slot_start, slot_start + duration)
            if cand is not None:
                return cand, "c_shifted_in_window"

    return None, "d_dropped"


class _HouseholdChangeSummary(BaseModel):
    household_id: str
    active_bookings: list[Booking] = Field(default_factory=list)
    dropped_tasks: list[Task] = Field(default_factory=list)
    cancelled_tasks: list[Task] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


def _render_disruption_template(
    summary: _HouseholdChangeSummary,
    disruption: Disruption,
    tasks_by_id: dict[str, Task],
    world: WorldState,
    language: Language,
) -> str:
    """Deterministic WhatsApp-style template guaranteed to pass check_message_facts."""
    helper_map = world.helper_map()
    history_map = world.history_map()
    unavail_name = (
        helper_map[disruption.helper_id].name
        if disruption.helper_id and disruption.helper_id in helper_map
        else None
    )

    parts: list[str] = []
    if disruption.kind == DisruptionKind.HELPER_UNAVAILABLE and unavail_name:
        if language == Language.HINGLISH:
            parts.append(f"{unavail_name} aaj nahi aa payengi.")
        else:
            parts.append(f"{unavail_name} is unavailable today.")
    elif disruption.kind == DisruptionKind.HELPER_LATE and unavail_name:
        if language == Language.HINGLISH:
            parts.append(f"{unavail_name} thoda late ho rahi hain.")
        else:
            parts.append(f"{unavail_name} is running late.")
    elif disruption.kind == DisruptionKind.HOUSEHOLD_CANCEL:
        if language == Language.HINGLISH:
            parts.append("Aapki booking cancel kar di gayi hai.")
        else:
            parts.append("Your scheduled booking has been cancelled as requested.")

    for b in sorted(summary.active_bookings, key=lambda x: (x.start, x.id)):
        h_name = helper_map[b.helper_id].name if b.helper_id in helper_map else b.helper_id
        s_ist = b.start.astimezone(IST)
        e_ist = b.end.astimezone(IST)
        served_before = history_map.get((summary.household_id, b.helper_id), 0) > 0
        pending_tag = (
            " (approval pending hai)"
            if language == Language.HINGLISH and b.status == BookingStatus.PENDING_APPROVAL
            else " (pending approval)"
            if b.status == BookingStatus.PENDING_APPROVAL
            else ""
        )
        if language == Language.HINGLISH:
            cont = ", jo pehle bhi aapke ghar aa chuki hain" if served_before else ""
            parts.append(
                f"{h_name} {s_ist.strftime('%a %H:%M')}-{e_ist.strftime('%H:%M')} "
                f"aayengi{cont}{pending_tag}."
            )
        else:
            cont = " (who has served your home before)" if served_before else ""
            t = tasks_by_id.get(b.task_id)
            t_lbl = t.type.value.replace("_", " ") if t is not None else "service"
            parts.append(
                f"{h_name} will handle {t_lbl} on "
                f"{s_ist.strftime('%a %H:%M')}-{e_ist.strftime('%H:%M')}{cont}{pending_tag}."
            )

    for t in summary.dropped_tasks:
        t_lbl = t.type.value.replace("_", " ")
        if language == Language.HINGLISH:
            parts.append(
                f"Maaf kijiye, {t_lbl} ke liye koi replacement helper uplabdh nahi hai "
                "(ops approval pending)."
            )
        else:
            parts.append(
                f"Sorry, no replacement helper is available for {t_lbl}; "
                "it has been marked unassigned pending ops review."
            )

    if not parts:
        return "HomeOps schedule update."
    return " ".join(parts)


def _generate_disruption_outbox(
    summaries: dict[str, _HouseholdChangeSummary],
    disruption: Disruption,
    tasks_by_id: dict[str, Task],
    world: WorldState,
    client: LLMClient,
    *,
    language_by_household: dict[str, Language] | None,
    id_prefix: str,
    trace_sink: dict[str, Any] | None = None,
) -> list[OutboxMessage]:
    default_lang = detect_language(disruption.raw_text)
    system_prompt = load_prompt(DEFAULT_DISRUPTION_OUTBOX_PROMPT_PATH)
    helper_map = world.helper_map()
    history_map = world.history_map()

    allowed_hids = {disruption.helper_id} if disruption.helper_id else set()
    unavail_name = (
        helper_map[disruption.helper_id].name
        if disruption.helper_id and disruption.helper_id in helper_map
        else "none"
    )

    messages_out: list[OutboxMessage] = []
    stats_acc: list[CallStats] = []
    fallbacks: list[dict[str, Any]] = []
    created_at = disruption.start.astimezone(IST)

    for idx, hh_id in enumerate(sorted(summaries), start=1):
        summary = summaries[hh_id]
        lang = (language_by_household or {}).get(hh_id, default_lang)

        active_lines: list[str] = []
        for b in sorted(summary.active_bookings, key=lambda x: (x.start, x.id)):
            h_name = helper_map[b.helper_id].name if b.helper_id in helper_map else b.helper_id
            served = history_map.get((hh_id, b.helper_id), 0) > 0
            t = tasks_by_id.get(b.task_id)
            t_lbl = t.type.value if t is not None else "service"
            active_lines.append(
                f"- {b.start.astimezone(IST).strftime('%a %H:%M')}-"
                f"{b.end.astimezone(IST).strftime('%H:%M')}: {t_lbl} with {h_name} "
                f"(served_before={'yes' if served else 'no'}) [{b.status.value}]"
            )

        dropped_lines = [
            f"- DROPPED (no replacement): {t.type.value} "
            f"({t.window_start.astimezone(IST).strftime('%a %H:%M')}-"
            f"{t.window_end.astimezone(IST).strftime('%H:%M')})"
            for t in summary.dropped_tasks
        ]
        cancelled_lines = [
            f"- CANCELLED by household: {t.type.value}" for t in summary.cancelled_tasks
        ]

        user_prompt = "\n".join(
            [
                f"Language: {lang.value}",
                f"Household: {hh_id}",
                f"Disruption: {disruption.kind.value} (helper={unavail_name})",
                "Updated Bookings:",
                *(active_lines or ["- None"]),
                *(["Dropped Tasks:", *dropped_lines] if dropped_lines else []),
                *(["Cancelled Tasks:", *cancelled_lines] if cancelled_lines else []),
            ]
        )
        llm_messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        draft_text: str | None = None
        fallback_errors: list[str] = []
        try:
            draft, st = client.structured(llm_messages, OutboxDraft, think=False)
            stats_acc.append(st)
            if summary.active_bookings:
                fc = check_message_facts(
                    draft.text,
                    summary.active_bookings,
                    world,
                    allowed_mentioned_helper_ids=allowed_hids,
                )
                if fc.ok:
                    draft_text = draft.text.strip()
                else:
                    fallback_errors = fc.errors
            else:
                # For dropped/cancelled tasks (0 active bookings), ensure no random helper invented.
                msg_lower = draft.text.lower()
                bad_helpers = [
                    h.name
                    for hid, h in sorted(helper_map.items())
                    if hid not in allowed_hids
                    and re.search(rf"\b{re.escape(h.name.lower())}\b", msg_lower)
                ]
                if bad_helpers:
                    fallback_errors = [
                        f"Unexpected helper name mentioned: {', '.join(bad_helpers)}"
                    ]
                else:
                    draft_text = draft.text.strip()
        except StructuredOutputError as exc:
            stats_acc.append(exc.stats)
            fallback_errors = [f"StructuredOutputError: {exc.validation_error}"]

        if draft_text is None:
            logger.warning(
                "Disruption outbox fact check failed for %s (%s); falling back to template",
                hh_id,
                "; ".join(fallback_errors),
            )
            fallbacks.append({"household_id": hh_id, "errors": fallback_errors})
            draft_text = _render_disruption_template(summary, disruption, tasks_by_id, world, lang)

        related_ids = [b.id for b in summary.active_bookings]
        messages_out.append(
            OutboxMessage(
                id=f"{id_prefix}_{idx}",
                household_id=hh_id,
                text=draft_text,
                language=lang,
                created_at=created_at,
                related_booking_ids=related_ids,
            )
        )

    if trace_sink is not None:
        total = len(messages_out)
        trace_sink.update(
            {
                "prompt_version": DEFAULT_DISRUPTION_OUTBOX_PROMPT_PATH.name,
                "messages_generated": total,
                "fallback_count": len(fallbacks),
                "fallback_rate": round(len(fallbacks) / total, 4) if total else 0.0,
                "fallbacks": fallbacks,
                "latency_ms": round(sum(s.latency_ms for s in stats_acc), 2),
                "prompt_tokens": sum(s.prompt_tokens for s in stats_acc),
                "output_tokens": sum(s.output_tokens for s in stats_acc),
            }
        )
    return messages_out


def _infer_add_task_from_disruption(
    disruption: Disruption,
    catalog: TaskCatalog,
    spec: AddTaskSpec | None,
    *,
    task_id: str,
) -> Task:
    if disruption.household_id is None:
        raise ValueError("household_add disruption requires household_id")

    if spec is not None:
        task_type = spec.type
        details = spec.details
        people_count = spec.people_count
    else:
        raw_l = disruption.raw_text.lower()
        if "deep clean" in raw_l:
            task_type = TaskType.DEEP_CLEANING
        elif "dish" in raw_l or "bartan" in raw_l:
            task_type = TaskType.DISHWASHING
        elif "iron" in raw_l or "istri" in raw_l:
            task_type = TaskType.IRONING
        elif "laundry" in raw_l or "kapde" in raw_l:
            task_type = TaskType.LAUNDRY
        elif "cook" in raw_l or "khana" in raw_l or "dinner" in raw_l or "lunch" in raw_l:
            task_type = TaskType.COOKING
        else:
            task_type = TaskType.CLEANING
        details = ""
        people_count = None

    resolved = catalog.resolve(task_type, details=details, people_count=people_count)
    return Task(
        id=task_id,
        household_id=disruption.household_id,
        type=task_type,
        details=details,
        duration_min=resolved.duration_min,
        required_skills=set(resolved.required_skills),
        window_start=disruption.start,
        window_end=disruption.end,
        people_count=people_count,
        source_request_id=disruption.id,
    )


def _persist_disruption_atomic(
    session: Session,
    disruption: Disruption,
    idem_hash: str,
    result: AgentResult,
) -> None:
    try:
        session.merge(DisruptionRow.from_model(disruption, idempotency_hash=idem_hash))
        for t in result.tasks:
            session.merge(TaskRow.from_model(t))
        for b in result.bookings:
            session.merge(BookingRow.from_model(b))
        for apr in result.approvals:
            session.merge(ApprovalRequestRow.from_model(apr))
        for msg in result.messages:
            session.merge(OutboxMessageRow.from_model(msg))
        session.merge(AgentResultRow.from_model(result))
        session.commit()
    except Exception:
        session.rollback()
        raise


def _already_processed(
    idem_hash: str,
    *,
    session: Session | None,
    processed_hashes: set[str] | None,
) -> bool:
    if processed_hashes is not None and idem_hash in processed_hashes:
        return True
    if session is not None:
        existing = session.scalar(
            select(DisruptionRow).where(DisruptionRow.idempotency_hash == idem_hash)
        )
        if existing is not None:
            return True
    return False


def reschedule(
    disruption: Disruption,
    world: WorldState,
    schedule: Schedule,
    client: LLMClient,
    *,
    delay_minutes: int | None = None,
    add_task: Task | None = None,
    add_task_spec: AddTaskSpec | None = None,
    language_by_household: dict[str, Language] | None = None,
    session: Session | None = None,
    processed_hashes: set[str] | None = None,
    catalog: TaskCatalog | None = None,
    use_solver: bool = False,
    solver_time_limit_s: float = 5.0,
    trace_id: str | None = None,
    traces_dir: Path | None = None,
) -> AgentResult:
    """Minimally reschedule affected bookings while freezing all unaffected bookings.

    Invariants enforced before returning/committing:
    - validate_schedule(world, after_schedule) == [] (validator always ON)
    - churn(schedule, after_schedule, affected) == 0 (raises ChurnInvariantError if violated)
    - Idempotent by hash of (kind, helper, household, start, end).
    """
    tid = trace_id or f"dis_{uuid.uuid4().hex[:12]}"
    req_tag = tid[-8:]
    idem_hash = disruption_idempotency_hash(disruption)

    # Idempotency check: same disruption processed twice changes nothing the second time.
    if _already_processed(idem_hash, session=session, processed_hashes=processed_hashes):
        tasks_unchanged = list(
            {e.task.id: e.task for e in schedule.entries if e.task is not None}.values()
        )
        bookings_unchanged = [e.booking for e in schedule.entries]
        return AgentResult(
            outcome=AgentOutcome.ASSIGN,
            tasks=tasks_unchanged,
            bookings=bookings_unchanged,
            approvals=[],
            messages=[],
            trace_id=tid,
        )

    affected_ids = affected_bookings(disruption, schedule)
    frozen_entries = [e for e in schedule.entries if e.booking.id not in affected_ids]
    affected_entries = sorted(
        [e for e in schedule.entries if e.booking.id in affected_ids],
        key=lambda e: (e.booking.start, e.booking.id),
    )

    working_entries: list[ScheduledBooking] = list(frozen_entries)
    resolved_entries: list[ScheduledBooking] = []
    approvals: list[ApprovalRequest] = []
    hh_summaries: dict[str, _HouseholdChangeSummary] = {}
    helper_map = world.helper_map()
    new_tasks: list[Task] = []
    outcome = AgentOutcome.ASSIGN
    refusal_reason: str | None = None
    decisions_log: list[dict[str, Any]] = []

    def _hh_summary(hh_id: str) -> _HouseholdChangeSummary:
        if hh_id not in hh_summaries:
            hh_summaries[hh_id] = _HouseholdChangeSummary(household_id=hh_id)
        return hh_summaries[hh_id]

    if disruption.kind == DisruptionKind.HELPER_UNAVAILABLE:
        if use_solver and affected_entries:
            affected_tasks: list[Task] = []
            orig_by_task_id: dict[str, ScheduledBooking] = {}
            id_overrides: dict[str, str] = {}
            pref_slots: dict[str, datetime] = {}
            for orig in affected_entries:
                task = orig.resolved_task()
                if task is not None:
                    affected_tasks.append(task)
                    orig_by_task_id[task.id] = orig
                    id_overrides[task.id] = orig.booking.id
                    pref_slots[task.id] = orig.booking.start

            disallowed_map: dict[str, list[tuple[datetime, datetime]]] = {}
            if disruption.helper_id is not None:
                disallowed_map[disruption.helper_id] = [(disruption.start, disruption.end)]

            solver_res = assign_with_solver(
                affected_tasks,
                world,
                frozen_entries,
                time_limit_s=solver_time_limit_s,
                booking_id_overrides=id_overrides,
                disallowed_helper_intervals=disallowed_map,
                preferred_slots=pref_slots,
            )
            solved_by_bid = {b.id: b for b in solver_res.bookings}

            for idx, orig in enumerate(affected_entries, start=1):
                task = orig.resolved_task()
                hh_id = task.household_id if task is not None else "HH1"
                summary = _hh_summary(hh_id)
                solved_b = solved_by_bid.get(orig.booking.id)
                if solved_b is not None:
                    solved_entry = ScheduledBooking(booking=solved_b, task=task)
                    reasons = approval_reasons(orig, solved_entry, world.history)
                    if reasons:
                        pending_b = solved_b.model_copy(
                            update={"status": BookingStatus.PENDING_APPROVAL}
                        )
                        solved_entry = ScheduledBooking(booking=pending_b, task=task)
                        h_name = (
                            helper_map[pending_b.helper_id].name
                            if pending_b.helper_id in helper_map
                            else pending_b.helper_id
                        )
                        s_ist = pending_b.start.astimezone(IST)
                        e_ist = pending_b.end.astimezone(IST)
                        approvals.append(
                            ApprovalRequest(
                                id=f"APR_{req_tag}_{idx}",
                                change_summary=(
                                    f"Replace {orig.booking.helper_id} with {h_name} "
                                    f"({pending_b.helper_id}) on "
                                    f"{s_ist.strftime('%a %H:%M')}-{e_ist.strftime('%H:%M')}"
                                ),
                                reasons=[r.value for r in reasons],
                                status=ApprovalStatus.PENDING,
                                proposed_bookings=[pending_b],
                            )
                        )
                    working_entries.append(solved_entry)
                    resolved_entries.append(solved_entry)
                    summary.active_bookings.append(solved_entry.booking)
                    decisions_log.append(
                        {
                            "booking_id": orig.booking.id,
                            "strategy": "cpsat_solver",
                            "new_helper_id": solved_entry.booking.helper_id,
                            "status": solved_entry.booking.status.value,
                        }
                    )
                else:
                    cancelled_b = orig.booking.model_copy(
                        update={"status": BookingStatus.CANCELLED}
                    )
                    cancelled_entry = ScheduledBooking(booking=cancelled_b, task=orig.task)
                    working_entries.append(cancelled_entry)
                    resolved_entries.append(cancelled_entry)
                    drop_reasons = approval_reasons(orig, None, world.history)
                    reason_codes = [r.value for r in drop_reasons] or [
                        ApprovalReason.TASK_DROPPED.value
                    ]
                    t_label = task.type.value if task is not None else orig.booking.task_id
                    approvals.append(
                        ApprovalRequest(
                            id=f"APR_{req_tag}_{idx}",
                            change_summary=(
                                f"Drop {t_label} ({orig.booking.id}) for {hh_id}: "
                                "no valid replacement helper available"
                            ),
                            reasons=reason_codes,
                            status=ApprovalStatus.PENDING,
                            proposed_bookings=[],
                        )
                    )
                    if task is not None:
                        summary.dropped_tasks.append(task)
                    decisions_log.append(
                        {
                            "booking_id": orig.booking.id,
                            "strategy": "cpsat_dropped",
                            "status": "cancelled",
                        }
                    )
        else:
            for idx, orig in enumerate(affected_entries, start=1):
                task = orig.resolved_task()
                hh_id = task.household_id if task is not None else "HH1"
                summary = _hh_summary(hh_id)

                replacement, strategy = _find_replacement(orig, disruption, world, working_entries)
                if replacement is not None:
                    reasons = approval_reasons(orig, replacement, world.history)
                    if reasons:
                        pending_b = replacement.booking.model_copy(
                            update={"status": BookingStatus.PENDING_APPROVAL}
                        )
                        replacement = ScheduledBooking(booking=pending_b, task=replacement.task)
                        h_name = (
                            helper_map[pending_b.helper_id].name
                            if pending_b.helper_id in helper_map
                            else pending_b.helper_id
                        )
                        s_ist = pending_b.start.astimezone(IST)
                        e_ist = pending_b.end.astimezone(IST)
                        approvals.append(
                            ApprovalRequest(
                                id=f"APR_{req_tag}_{idx}",
                                change_summary=(
                                    f"Replace {orig.booking.helper_id} with {h_name} "
                                    f"({pending_b.helper_id}) on "
                                    f"{s_ist.strftime('%a %H:%M')}-{e_ist.strftime('%H:%M')}"
                                ),
                                reasons=[r.value for r in reasons],
                                status=ApprovalStatus.PENDING,
                                proposed_bookings=[pending_b],
                            )
                        )
                    working_entries.append(replacement)
                    resolved_entries.append(replacement)
                    summary.active_bookings.append(replacement.booking)
                    decisions_log.append(
                        {
                            "booking_id": orig.booking.id,
                            "strategy": strategy,
                            "new_helper_id": replacement.booking.helper_id,
                            "status": replacement.booking.status.value,
                        }
                    )
                else:
                    cancelled_b = orig.booking.model_copy(
                        update={"status": BookingStatus.CANCELLED}
                    )
                    cancelled_entry = ScheduledBooking(booking=cancelled_b, task=orig.task)
                    working_entries.append(cancelled_entry)
                    resolved_entries.append(cancelled_entry)
                    drop_reasons = approval_reasons(orig, None, world.history)
                    reason_codes = [r.value for r in drop_reasons] or [
                        ApprovalReason.TASK_DROPPED.value
                    ]
                    t_label = task.type.value if task is not None else orig.booking.task_id
                    approvals.append(
                        ApprovalRequest(
                            id=f"APR_{req_tag}_{idx}",
                            change_summary=(
                                f"Drop {t_label} ({orig.booking.id}) for {hh_id}: "
                                "no valid replacement helper available"
                            ),
                            reasons=reason_codes,
                            status=ApprovalStatus.PENDING,
                            proposed_bookings=[],
                        )
                    )
                    if task is not None:
                        summary.dropped_tasks.append(task)
                    decisions_log.append(
                        {
                            "booking_id": orig.booking.id,
                            "strategy": "d_dropped",
                            "status": "cancelled",
                        }
                    )

    elif disruption.kind == DisruptionKind.HELPER_LATE:
        effective_delay = (
            delay_minutes
            if delay_minutes is not None
            else (_extract_delay_minutes(disruption.raw_text) or 30)
        )
        delay_td = timedelta(minutes=effective_delay)

        for idx, orig in enumerate(affected_entries, start=1):
            task = orig.resolved_task()
            hh_id = task.household_id if task is not None else "HH1"
            summary = _hh_summary(hh_id)

            shifted_booking = Booking(
                id=orig.booking.id,
                task_id=orig.booking.task_id,
                helper_id=orig.booking.helper_id,
                start=orig.booking.start + delay_td,
                end=orig.booking.end + delay_td,
                status=BookingStatus.PLANNED,
            )
            shifted_entry = ScheduledBooking(booking=shifted_booking, task=task)
            if not validate_schedule(world, Schedule(entries=[*working_entries, shifted_entry])):
                reasons = approval_reasons(orig, shifted_entry, world.history)
                if reasons:
                    pending_b = shifted_booking.model_copy(
                        update={"status": BookingStatus.PENDING_APPROVAL}
                    )
                    shifted_entry = ScheduledBooking(booking=pending_b, task=task)
                    approvals.append(
                        ApprovalRequest(
                            id=f"APR_{req_tag}_{idx}",
                            change_summary=(
                                f"Shift {orig.booking.id} by +{effective_delay} min to "
                                f"{pending_b.start.astimezone(IST).strftime('%a %H:%M')}"
                            ),
                            reasons=[r.value for r in reasons],
                            status=ApprovalStatus.PENDING,
                            proposed_bookings=[pending_b],
                        )
                    )
                working_entries.append(shifted_entry)
                resolved_entries.append(shifted_entry)
                summary.active_bookings.append(shifted_entry.booking)
                decisions_log.append(
                    {
                        "booking_id": orig.booking.id,
                        "strategy": "late_shift_same_helper",
                        "delay_minutes": effective_delay,
                    }
                )
            else:
                # Shifting violates window/buffer/working_hours -> fall back to (a)->(b)->(c)->(d).
                replacement, strategy = _find_replacement(
                    orig,
                    disruption,
                    world,
                    working_entries,
                    late_earliest_start=orig.booking.start + delay_td,
                )
                if replacement is not None:
                    reasons = approval_reasons(orig, replacement, world.history)
                    if reasons:
                        pending_b = replacement.booking.model_copy(
                            update={"status": BookingStatus.PENDING_APPROVAL}
                        )
                        replacement = ScheduledBooking(booking=pending_b, task=replacement.task)
                        approvals.append(
                            ApprovalRequest(
                                id=f"APR_{req_tag}_{idx}",
                                change_summary=(
                                    f"Reassign {orig.booking.id} after late arrival to "
                                    f"{pending_b.helper_id}"
                                ),
                                reasons=[r.value for r in reasons],
                                status=ApprovalStatus.PENDING,
                                proposed_bookings=[pending_b],
                            )
                        )
                    working_entries.append(replacement)
                    resolved_entries.append(replacement)
                    summary.active_bookings.append(replacement.booking)
                    decisions_log.append(
                        {"booking_id": orig.booking.id, "strategy": f"late_fallback_{strategy}"}
                    )
                else:
                    cancelled_b = orig.booking.model_copy(
                        update={"status": BookingStatus.CANCELLED}
                    )
                    cancelled_entry = ScheduledBooking(booking=cancelled_b, task=orig.task)
                    working_entries.append(cancelled_entry)
                    resolved_entries.append(cancelled_entry)
                    drop_reasons = approval_reasons(orig, None, world.history)
                    approvals.append(
                        ApprovalRequest(
                            id=f"APR_{req_tag}_{idx}",
                            change_summary=(
                                f"Drop {orig.booking.id} for {hh_id}: "
                                f"+{effective_delay}m shift exceeds window and no replacement fits"
                            ),
                            reasons=[r.value for r in drop_reasons]
                            or [ApprovalReason.TASK_DROPPED.value],
                            status=ApprovalStatus.PENDING,
                            proposed_bookings=[],
                        )
                    )
                    if task is not None:
                        summary.dropped_tasks.append(task)
                    decisions_log.append(
                        {"booking_id": orig.booking.id, "strategy": "late_unfeasible_dropped"}
                    )

    elif disruption.kind == DisruptionKind.HOUSEHOLD_CANCEL:
        for orig in affected_entries:
            task = orig.resolved_task()
            hh_id = task.household_id if task is not None else (disruption.household_id or "HH1")
            summary = _hh_summary(hh_id)
            cancelled_b = orig.booking.model_copy(update={"status": BookingStatus.CANCELLED})
            cancelled_entry = ScheduledBooking(booking=cancelled_b, task=orig.task)
            working_entries.append(cancelled_entry)
            resolved_entries.append(cancelled_entry)
            if task is not None:
                summary.cancelled_tasks.append(task)
            decisions_log.append({"booking_id": orig.booking.id, "strategy": "household_cancelled"})

    elif disruption.kind == DisruptionKind.HOUSEHOLD_ADD:
        active_catalog = catalog if catalog is not None else load_catalog()
        extra_task = (
            add_task
            if add_task is not None
            else _infer_add_task_from_disruption(
                disruption, active_catalog, add_task_spec, task_id=f"T_ADD_{req_tag}"
            )
        )
        new_tasks.append(extra_task)
        summary = _hh_summary(extra_task.household_id)
        history_map = world.history_map()
        booked_map = _weekly_booked_minutes(world, working_entries)
        duration = timedelta(minutes=extra_task.duration_min)

        ranked_helpers = sorted(
            world.helpers,
            key=lambda h: (
                0 if history_map.get((extra_task.household_id, h.id), 0) > 0 else 1,
                -history_map.get((extra_task.household_id, h.id), 0),
                booked_map.get(h.id, 0.0),
                h.id,
            ),
        )
        placed: ScheduledBooking | None = None
        if use_solver:
            add_solver = assign_with_solver(
                [extra_task],
                world,
                working_entries,
                time_limit_s=solver_time_limit_s,
                booking_id_overrides={extra_task.id: f"B_ADD_{req_tag}"},
            )
            if add_solver.bookings:
                placed = ScheduledBooking(booking=add_solver.bookings[0], task=extra_task)
        else:
            for h in ranked_helpers:
                cursor = extra_task.window_start
                while cursor + duration <= extra_task.window_end:
                    cand_b = Booking(
                        id=f"B_ADD_{req_tag}",
                        task_id=extra_task.id,
                        helper_id=h.id,
                        start=cursor,
                        end=cursor + duration,
                        status=BookingStatus.PLANNED,
                    )
                    cand_entry = ScheduledBooking(booking=cand_b, task=extra_task)
                    if not validate_schedule(
                        world, Schedule(entries=[*working_entries, cand_entry])
                    ):
                        placed = cand_entry
                        break
                    cursor += SLOT_STEP
                if placed is not None:
                    break

        if placed is not None:
            reasons = approval_reasons(None, placed, world.history)
            if reasons:
                pending_b = placed.booking.model_copy(
                    update={"status": BookingStatus.PENDING_APPROVAL}
                )
                placed = ScheduledBooking(booking=pending_b, task=extra_task)
                approvals.append(
                    ApprovalRequest(
                        id=f"APR_{req_tag}_1",
                        change_summary=(
                            f"Add {extra_task.type.value} with {pending_b.helper_id} for "
                            f"{extra_task.household_id}"
                        ),
                        reasons=[r.value for r in reasons],
                        status=ApprovalStatus.PENDING,
                        proposed_bookings=[pending_b],
                    )
                )
            working_entries.append(placed)
            resolved_entries.append(placed)
            summary.active_bookings.append(placed.booking)
            decisions_log.append(
                {
                    "booking_id": placed.booking.id,
                    "strategy": "household_add_assigned",
                    "helper_id": placed.booking.helper_id,
                }
            )
        else:
            outcome = AgentOutcome.REFUSE
            refusal_reason = f"NO_VALID_ASSIGNMENT: could not place extra task {extra_task.id}"
            summary.dropped_tasks.append(extra_task)
            decisions_log.append({"task_id": extra_task.id, "strategy": "household_add_unfeasible"})

    after_schedule = Schedule(entries=working_entries)

    # Mandatory full-schedule validation (validator is ALWAYS on for disruptions).
    violations = validate_schedule(world, after_schedule)
    if violations:
        raise ScheduleInvariantError(
            "Post-disruption schedule failed validate_schedule(): "
            + "; ".join(f"{v.code.value}: {v.message}" for v in violations)
        )

    # Mandatory zero-churn invariant: unaffected bookings must NEVER move.
    actual_churn = churn(schedule, after_schedule, affected_ids)
    if actual_churn != 0:
        raise ChurnInvariantError(
            f"Disruption reschedule violated zero-churn invariant: churn={actual_churn}"
        )

    all_tasks_map: dict[str, Task] = {
        e.task.id: e.task for e in after_schedule.entries if e.task is not None
    }
    for nt in new_tasks:
        all_tasks_map[nt.id] = nt

    outbox_trace: dict[str, Any] = {}
    messages = (
        _generate_disruption_outbox(
            hh_summaries,
            disruption,
            all_tasks_map,
            world,
            client,
            language_by_household=language_by_household,
            id_prefix=f"MSG_{req_tag}",
            trace_sink=outbox_trace,
        )
        if hh_summaries
        else []
    )

    result = AgentResult(
        outcome=outcome,
        tasks=list(all_tasks_map.values()),
        bookings=[e.booking for e in after_schedule.entries],
        approvals=approvals,
        messages=messages,
        refusal_reason=refusal_reason,
        trace_id=tid,
    )

    if session is not None:
        _persist_disruption_atomic(session, disruption, idem_hash, result)
    if processed_hashes is not None:
        processed_hashes.add(idem_hash)

    if traces_dir is not None:
        traces_dir.mkdir(parents=True, exist_ok=True)
        trace_doc = {
            "trace_id": tid,
            "disruption": disruption.model_dump(mode="json"),
            "idempotency_hash": idem_hash,
            "affected_booking_ids": sorted(affected_ids),
            "churn": actual_churn,
            "violations": [],
            "decisions": decisions_log,
            "approvals": [a.model_dump(mode="json") for a in approvals],
            "outbox": outbox_trace,
            "messages": [m.model_dump(mode="json") for m in messages],
        }
        (traces_dir / f"{tid}.json").write_text(
            json.dumps(trace_doc, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    return result


def handle_disruption(
    text: str,
    world: WorldState,
    schedule: Schedule,
    reference_time: datetime,
    client: LLMClient,
    *,
    language_by_household: dict[str, Language] | None = None,
    session: Session | None = None,
    processed_hashes: set[str] | None = None,
    catalog: TaskCatalog | None = None,
    use_solver: bool = False,
    solver_time_limit_s: float = 5.0,
    think: bool | None = None,
    trace_id: str | None = None,
    traces_dir: Path | None = None,
) -> tuple[DisruptionParseResult, AgentResult]:
    """End-to-end disruption entry point: parse_disruption -> reschedule with idempotency."""
    tid = trace_id or f"dis_{uuid.uuid4().hex[:12]}"
    parsed = parse_disruption(text, world, reference_time, client, think=think)

    if parsed.outcome == AgentOutcome.CLARIFY:
        return parsed, AgentResult(
            outcome=AgentOutcome.CLARIFY,
            clarifying_question=parsed.clarifying_question,
            trace_id=tid,
        )

    if parsed.outcome == AgentOutcome.REFUSE or parsed.disruption is None:
        return parsed, AgentResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason=parsed.refusal_reason or "DISRUPTION_PARSE_FAILED",
            trace_id=tid,
        )

    res = reschedule(
        parsed.disruption,
        world,
        schedule,
        client,
        delay_minutes=parsed.delay_minutes,
        add_task_spec=parsed.add_task_spec,
        language_by_household=language_by_household,
        session=session,
        processed_hashes=processed_hashes,
        catalog=catalog,
        use_solver=use_solver,
        solver_time_limit_s=solver_time_limit_s,
        trace_id=tid,
        traces_dir=traces_dir,
    )
    return parsed, res
