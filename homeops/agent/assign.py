"""LLM assignment agent supporting prefetch and native tool modes + validator loop.

The LLM proposes assignments using short IDs (T#, H#, S#); deterministic code maps
them back to real IDs, rejects unoffered IDs, and validates with
homeops.constraints.validate_schedule() (single source of truth).
"""

from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

from homeops.agent.tools import (
    FindAvailableHelpersInput,
    GetHouseholdHistoryInput,
    TimeSlot,
    find_available_helpers,
    get_household_history,
)
from homeops.agent.understand import load_prompt
from homeops.constraints import (
    Schedule,
    ScheduledBooking,
    Violation,
    ViolationCode,
    WorldState,
    validate_schedule,
)
from homeops.llm.client import (
    CallStats,
    LLMClient,
    StructuredOutputError,
    load_llm_config,
)
from homeops.models import (
    AgentOutcome,
    AgentResult,
    Booking,
    BookingStatus,
    Helper,
    Task,
)
from homeops.time_rules import IST

DEFAULT_ASSIGN_PROMPT_PATH = (
    Path(__file__).resolve().parent.parent.parent / "prompts" / "assign_v1.md"
)
MAX_VALIDATOR_ROUNDS = 3
MAX_NATIVE_TOOL_CALLS = 8
TOP_K_CANDIDATES = 5
MAX_OFFERED_SLOTS_PER_HELPER = 4


class UnassignedReason(StrEnum):
    """Reason why a task could not be assigned by the model."""

    NO_CANDIDATES = "NO_CANDIDATES"
    CONFLICT = "CONFLICT"
    DAILY_CAP = "DAILY_CAP"
    OTHER = "OTHER"


class ProposedAssignment(BaseModel):
    """One task assignment (or explicit unassigned reason) using short IDs."""

    task: str = Field(min_length=1, description="Short task ID such as T1")
    helper: str | None = Field(default=None, description="Short helper ID such as H1, or null")
    slot: str | None = Field(default=None, description="Short slot ID such as S1, or null")
    unassigned_reason: UnassignedReason | None = Field(
        default=None,
        description="Set ONLY when helper and slot are null.",
    )

    @model_validator(mode="after")
    def _validate_choice(self) -> ProposedAssignment:
        has_helper = self.helper is not None and self.helper.strip() != ""
        has_slot = self.slot is not None and self.slot.strip() != ""
        if not has_helper:
            self.helper = None
        if not has_slot:
            self.slot = None
        has_assigned = has_helper and has_slot
        if has_helper != has_slot:
            raise ValueError("Provide both helper and slot together, or both null")
        if has_assigned and self.unassigned_reason is not None:
            raise ValueError("Set unassigned_reason to null when helper and slot are provided")
        if not has_assigned and self.unassigned_reason is None:
            raise ValueError("Provide either (helper, slot) or unassigned_reason")
        return self


class AssignProposalResponse(BaseModel):
    """Structured output returned by the assignment LLM."""

    assignments: list[ProposedAssignment] = Field(default_factory=list)


class _ShortIdRegistry:
    """Bidirectional short-ID map (T#, H#, S#) and offered-slot whitelist."""

    def __init__(self, tasks: list[Task], world: WorldState) -> None:
        self.tasks = list(tasks)
        self.short_to_task: dict[str, Task] = {}
        self.task_id_to_short: dict[str, str] = {}
        for idx, task in enumerate(self.tasks, start=1):
            short = f"T{idx}"
            self.short_to_task[short] = task
            self.task_id_to_short[task.id] = short

        self.short_to_helper: dict[str, Helper] = {}
        self.helper_id_to_short: dict[str, str] = {}
        for idx, helper in enumerate(world.helpers, start=1):
            short = f"H{idx}"
            self.short_to_helper[short] = helper
            self.helper_id_to_short[helper.id] = short

        # Offered (task_short, helper_short, slot_short) -> TimeSlot
        self.offered_slots: dict[tuple[str, str, str], TimeSlot] = {}
        self.tasks_with_candidates: set[str] = set()

    def register_candidates(
        self,
        task_short: str,
        world: WorldState,
        committed_schedule: Schedule,
    ) -> list[dict[str, Any]]:
        """Run find_available_helpers, rank top-5, register short IDs, and return compact rows."""
        task = self.short_to_task[task_short]
        out = find_available_helpers(
            FindAvailableHelpersInput(task_id=task.id),
            world=world,
            tasks=self.tasks,
            committed_schedule=committed_schedule,
            max_slots_per_helper=MAX_OFFERED_SLOTS_PER_HELPER,
        )
        ranked = sorted(
            out.candidates,
            key=lambda c: (
                0 if c.served_household_before else 1,
                c.booked_minutes_this_week,
                c.helper_id,
            ),
        )[:TOP_K_CANDIDATES]

        rows: list[dict[str, Any]] = []
        if ranked:
            self.tasks_with_candidates.add(task_short)
        for cand in ranked:
            h_short = self.helper_id_to_short[cand.helper_id]
            slot_strs: list[str] = []
            slot_objs: list[dict[str, str]] = []
            for s_idx, slot in enumerate(cand.free_slots, start=1):
                s_short = f"S{s_idx}"
                self.offered_slots[(task_short, h_short, s_short)] = slot
                s_ist = slot.start.astimezone(IST)
                e_ist = slot.end.astimezone(IST)
                t_range = f"{s_ist.strftime('%H:%M')}-{e_ist.strftime('%H:%M')}"
                slot_strs.append(f"{s_short}={t_range}")
                slot_objs.append({"slot": s_short, "time": t_range})
            rows.append(
                {
                    "helper": h_short,
                    "name": cand.name,
                    "served_before": "yes" if cand.served_household_before else "no",
                    "booked_min": int(cand.booked_minutes_this_week),
                    "cap_min": cand.daily_cap_minutes,
                    "slots": slot_strs,
                    "slot_options": slot_objs,
                }
            )
        return rows


def _format_prefetch_table(
    registry: _ShortIdRegistry,
    world: WorldState,
    committed_schedule: Schedule,
) -> str:
    lines: list[str] = ["Tasks and top available candidates (ranked by continuity, then load):"]
    for t_short, task in registry.short_to_task.items():
        w_start = task.window_start.astimezone(IST)
        w_end = task.window_end.astimezone(IST)
        header = (
            f"{t_short} ({task.type.value}, {w_start.strftime('%a %H:%M')}-"
            f"{w_end.strftime('%H:%M')}, {task.duration_min}m, hh={task.household_id}):"
        )
        rows = registry.register_candidates(t_short, world, committed_schedule)
        if not rows:
            lines.append(f"{header} NO_CANDIDATES")
        else:
            cand_parts = [
                (
                    f"{r['helper']}(served_before={r['served_before']}, "
                    f"booked_min={r['booked_min']}, cap={r['cap_min']}) "
                    f"[{', '.join(r['slots'])}]"
                )
                for r in rows
            ]
            lines.append(f"{header} " + "; ".join(cand_parts))
    return "\n".join(lines)


def _build_native_assign_tools() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "find_available_helpers",
                "description": (
                    "Find available helpers and free slots (S1..S4) for a task short ID (e.g. T1)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "Short task ID such as T1",
                        }
                    },
                    "required": ["task_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_household_history",
                "description": "Get helpers who have previously served a household.",
                "parameters": GetHouseholdHistoryInput.model_json_schema(),
            },
        },
        {
            "type": "function",
            "function": {
                "name": "propose_assignments",
                "description": (
                    "Submit the final assignment list for all tasks using offered short IDs."
                ),
                "parameters": AssignProposalResponse.model_json_schema(),
            },
        },
    ]


def _format_violation_compact(
    v: Violation,
    registry: _ShortIdRegistry,
    booking_to_task_short: dict[str, str],
) -> str:
    h_short = (
        registry.helper_id_to_short.get(v.helper_id, v.helper_id)
        if v.helper_id is not None
        else "?"
    )
    t_shorts = [booking_to_task_short.get(bid, bid) for bid in v.booking_ids]
    if v.code == ViolationCode.OVERLAP:
        return f"{h_short} overlaps: {' and '.join(t_shorts)}"
    if v.code == ViolationCode.TRAVEL_BUFFER:
        return f"{h_short} travel buffer too short between: {' and '.join(t_shorts)}"
    if v.code == ViolationCode.DAILY_CAP_EXCEEDED:
        return f"{h_short} daily cap exceeded on: {', '.join(t_shorts)}"
    return f"{v.code.value} ({h_short}): {', '.join(t_shorts)} - {v.message}"


def _materialize_proposal(
    proposal: AssignProposalResponse,
    registry: _ShortIdRegistry,
    *,
    booking_id_prefix: str,
) -> tuple[list[ScheduledBooking], list[str], dict[str, str], set[str]]:
    """Map short IDs to real Bookings; collect unoffered/duplicate ID errors."""
    entries: list[ScheduledBooking] = []
    errors: list[str] = []
    booking_to_task_short: dict[str, str] = {}
    seen_tasks: set[str] = set()
    explicitly_unassigned: set[str] = set()

    for idx, item in enumerate(proposal.assignments, start=1):
        t_short = item.task.strip()
        if t_short not in registry.short_to_task:
            errors.append(f"Unknown task short ID: {t_short!r}")
            continue
        if t_short in seen_tasks:
            errors.append(f"Duplicate proposal entry for {t_short}")
            continue
        seen_tasks.add(t_short)

        if item.helper is None or item.slot is None:
            explicitly_unassigned.add(t_short)
            continue

        h_short = item.helper.strip()
        s_short = item.slot.strip()
        slot = registry.offered_slots.get((t_short, h_short, s_short))
        if slot is None:
            errors.append(
                f"Rejected unoffered assignment: {t_short} -> helper={h_short!r}, slot={s_short!r}"
            )
            continue

        task = registry.short_to_task[t_short]
        helper = registry.short_to_helper[h_short]
        booking_id = f"{booking_id_prefix}_{idx}"
        booking = Booking(
            id=booking_id,
            task_id=task.id,
            helper_id=helper.id,
            start=slot.start,
            end=slot.end,
            status=BookingStatus.PLANNED,
        )
        entries.append(ScheduledBooking(booking=booking, task=task))
        booking_to_task_short[booking_id] = t_short

    missing_tasks = [t for t in registry.short_to_task if t not in seen_tasks]
    for m_task in missing_tasks:
        errors.append(f"Missing assignment entry for {m_task}")

    return entries, errors, booking_to_task_short, explicitly_unassigned


def _structured_with_one_repair(
    client: LLMClient,
    messages: list[dict[str, Any]],
    *,
    think: bool,
    stats_acc: list[CallStats],
) -> tuple[AssignProposalResponse | None, str | None]:
    try:
        parsed, st = client.structured(messages, AssignProposalResponse, think=think)
        stats_acc.append(st)
        return parsed, None
    except StructuredOutputError as first_err:
        stats_acc.append(first_err.stats)
        repair_msgs = [
            *messages,
            {"role": "assistant", "content": first_err.raw_content},
            {
                "role": "user",
                "content": (
                    f"Schema validation error:\n{first_err.validation_error}\n"
                    "Return valid JSON matching AssignProposalResponse."
                ),
            },
        ]
        try:
            parsed_retry, st_retry = client.structured(
                repair_msgs, AssignProposalResponse, think=think
            )
            stats_acc.append(st_retry.model_copy(update={"retries": 1}))
            return parsed_retry, None
        except StructuredOutputError as second_err:
            stats_acc.append(second_err.stats.model_copy(update={"retries": 1}))
            return None, second_err.validation_error


def _run_native_proposal(
    registry: _ShortIdRegistry,
    world: WorldState,
    committed_schedule: Schedule,
    client: LLMClient,
    system_prompt: str,
    *,
    think: bool,
    stats_acc: list[CallStats],
    tool_log: list[dict[str, Any]],
) -> tuple[AssignProposalResponse | None, list[dict[str, Any]], str | None]:
    """Run native tool-calling loop with a hard cap of MAX_NATIVE_TOOL_CALLS tool calls."""
    task_lines = [
        (
            f"- {t_short}: {t.type.value} ({t.details or 'standard'}), "
            f"hh={t.household_id}, {t.window_start.astimezone(IST).strftime('%a %H:%M')}-"
            f"{t.window_end.astimezone(IST).strftime('%H:%M')} ({t.duration_min}m)"
        )
        for t_short, t in registry.short_to_task.items()
    ]
    native_rules = (
        f"{system_prompt}\n\n"
        f"Tool-calling instructions (max {MAX_NATIVE_TOOL_CALLS} tool calls total):\n"
        "- Call `find_available_helpers` for tasks you need candidates for.\n"
        "- Call `propose_assignments` with short IDs (`T#`, `H#`, `S#`) to finish."
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": native_rules},
        {"role": "user", "content": "Assign these tasks:\n" + "\n".join(task_lines)},
    ]
    tools = _build_native_assign_tools()
    tool_calls_used = 0

    while tool_calls_used < MAX_NATIVE_TOOL_CALLS:
        calls, st = client.tool_call(messages, tools, think=think)
        stats_acc.append(st)
        if not calls:
            break

        assistant_calls: list[dict[str, Any]] = []
        tool_responses: list[dict[str, Any]] = []
        final_proposal: AssignProposalResponse | None = None

        for tc in calls:
            if tool_calls_used >= MAX_NATIVE_TOOL_CALLS:
                break
            tool_calls_used += 1
            assistant_calls.append({"function": {"name": tc.name, "arguments": tc.arguments}})

            if tc.name == "propose_assignments":
                tool_log.append({"tool": tc.name, "args": tc.arguments})
                try:
                    final_proposal = AssignProposalResponse.model_validate(tc.arguments)
                except (ValidationError, ValueError) as exc:
                    tool_responses.append(
                        {
                            "role": "tool",
                            "content": json.dumps({"error": str(exc)}),
                        }
                    )
                    continue
                messages.append({"role": "assistant", "content": "", "tool_calls": assistant_calls})
                tool_responses.append(
                    {"role": "tool", "content": json.dumps({"status": "submitted"})}
                )
                messages.extend(tool_responses)
                return final_proposal, messages, None

            if tc.name == "find_available_helpers":
                raw_tid = str(tc.arguments.get("task_id", "")).strip()
                t_short = (
                    raw_tid
                    if raw_tid in registry.short_to_task
                    else registry.task_id_to_short.get(raw_tid, "")
                )
                if not t_short:
                    resp_obj: dict[str, Any] = {"error": f"Unknown task_id: {raw_tid}"}
                else:
                    rows = registry.register_candidates(t_short, world, committed_schedule)
                    tool_rows = [
                        {
                            "helper": r["helper"],
                            "name": r["name"],
                            "served_before": r["served_before"],
                            "booked_min": r["booked_min"],
                            "cap_min": r["cap_min"],
                            "slots": r["slot_options"],
                        }
                        for r in rows
                    ]
                    resp_obj = {"task": t_short, "candidates": tool_rows}
                tool_log.append(
                    {
                        "tool": tc.name,
                        "args": tc.arguments,
                        "result_count": len(resp_obj.get("candidates", [])),
                    }
                )
                tool_responses.append({"role": "tool", "content": json.dumps(resp_obj)})
            elif tc.name == "get_household_history":
                hh_id = str(tc.arguments.get("household_id", "")).strip()
                hist_out = get_household_history(
                    GetHouseholdHistoryInput(household_id=hh_id),
                    world=world,
                )
                compact_hist = [
                    {
                        "helper": registry.helper_id_to_short.get(item.helper_id, item.helper_id),
                        "name": item.helper_name,
                        "times_served": item.times_served,
                    }
                    for item in hist_out.history
                ]
                tool_log.append(
                    {"tool": tc.name, "args": tc.arguments, "result_count": len(compact_hist)}
                )
                tool_responses.append(
                    {
                        "role": "tool",
                        "content": json.dumps({"household_id": hh_id, "history": compact_hist}),
                    }
                )
            else:
                tool_log.append({"tool": tc.name, "args": tc.arguments, "error": "unknown_tool"})
                tool_responses.append(
                    {"role": "tool", "content": json.dumps({"error": f"Unknown tool {tc.name}"})}
                )

        messages.append({"role": "assistant", "content": "", "tool_calls": assistant_calls})
        messages.extend(tool_responses)

    # Hard cap reached or model stopped calling tools -> request final structured proposal.
    messages.append(
        {
            "role": "user",
            "content": (
                "Tool-call limit reached. Return your final AssignProposalResponse JSON now "
                "using ONLY the offered T#, H#, S# IDs "
                "(or set unassigned_reason for unqueried tasks)."
            ),
        }
    )
    proposal, err = _structured_with_one_repair(client, messages, think=think, stats_acc=stats_acc)
    return proposal, messages, err


def assign_tasks(
    tasks: list[Task],
    world: WorldState,
    client: LLMClient,
    use_validator: bool = True,
    *,
    existing_schedule: Schedule | None = None,
    tool_mode: Literal["prefetch", "native"] | None = None,
    prompt_path: Path = DEFAULT_ASSIGN_PROMPT_PATH,
    think: bool | None = None,
    booking_id_prefix: str = "B_AGT",
    trace_id: str = "assign-trace",
    trace_sink: dict[str, Any] | None = None,
) -> AgentResult:
    """Assign tasks using Qwen3 8B in prefetch or native tool mode with optional validator loop."""
    if not tasks:
        if trace_sink is not None:
            trace_sink.update(
                {
                    "tool_mode": tool_mode or "prefetch",
                    "prompt_version": prompt_path.name,
                    "rounds_used": 0,
                    "tool_calls": [],
                    "violations_by_round": [],
                    "latency_ms": 0.0,
                    "prompt_tokens": 0,
                    "output_tokens": 0,
                    "retries": 0,
                }
            )
        return AgentResult(outcome=AgentOutcome.ASSIGN, tasks=[], bookings=[], trace_id=trace_id)

    cfg = getattr(client, "config", None) or load_llm_config()
    active_mode: Literal["prefetch", "native"] = tool_mode or cfg.tool_mode
    active_think = cfg.step_think("assign", default=False) if think is None else think
    committed = existing_schedule if existing_schedule is not None else Schedule()
    system_prompt = load_prompt(prompt_path)

    registry = _ShortIdRegistry(tasks, world)
    stats_acc: list[CallStats] = []
    tool_log: list[dict[str, Any]] = []
    violations_by_round: list[list[str]] = []

    if active_mode == "prefetch":
        table = _format_prefetch_table(registry, world, committed)
        tool_log.append(
            {
                "tool": "prefetch_find_available_helpers",
                "tasks": len(tasks),
                "offered_slots": len(registry.offered_slots),
            }
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": table},
        ]
        proposal, schema_err = _structured_with_one_repair(
            client, messages, think=active_think, stats_acc=stats_acc
        )
    else:
        proposal, messages, schema_err = _run_native_proposal(
            registry,
            world,
            committed,
            client,
            system_prompt,
            think=active_think,
            stats_acc=stats_acc,
            tool_log=tool_log,
        )

    def _populate_trace(rounds_used: int) -> None:
        if trace_sink is None:
            return
        trace_sink.update(
            {
                "tool_mode": active_mode,
                "prompt_version": prompt_path.name,
                "use_validator": use_validator,
                "rounds_used": rounds_used,
                "tool_calls": tool_log,
                "violations_by_round": violations_by_round,
                "latency_ms": round(sum(s.latency_ms for s in stats_acc), 2),
                "prompt_tokens": sum(s.prompt_tokens for s in stats_acc),
                "output_tokens": sum(s.output_tokens for s in stats_acc),
                "retries": sum(s.retries for s in stats_acc),
            }
        )

    if proposal is None:
        _populate_trace(rounds_used=1)
        return AgentResult(
            outcome=AgentOutcome.REFUSE,
            tasks=tasks,
            bookings=[],
            refusal_reason=f"MODEL_OUTPUT_INVALID: {schema_err}",
            trace_id=trace_id,
        )

    if not use_validator:
        proposed_entries, id_errors, b_to_t, _ = _materialize_proposal(
            proposal, registry, booking_id_prefix=booking_id_prefix
        )
        # Measure (without blocking) for trace observability in ablation mode.
        trial_sched = Schedule(entries=[*committed.entries, *proposed_entries])
        raw_violations = validate_schedule(world, trial_sched)
        round_notes = [
            *id_errors,
            *[_format_violation_compact(v, registry, b_to_t) for v in raw_violations],
        ]
        violations_by_round.append(round_notes)
        _populate_trace(rounds_used=1)
        bookings = [e.booking for e in proposed_entries]
        if not bookings and tasks:
            return AgentResult(
                outcome=AgentOutcome.REFUSE,
                tasks=tasks,
                bookings=[],
                refusal_reason="NO_VALID_ASSIGNMENT: model proposed no valid bookings",
                trace_id=trace_id,
            )
        return AgentResult(
            outcome=AgentOutcome.ASSIGN,
            tasks=tasks,
            bookings=bookings,
            trace_id=trace_id,
        )

    # use_validator=True: up to MAX_VALIDATOR_ROUNDS rounds of validation + compact feedback.
    current_proposal = proposal
    rounds_used = 0
    last_entries: list[ScheduledBooking] = []
    last_unassigned: set[str] = set()

    for round_num in range(1, MAX_VALIDATOR_ROUNDS + 1):
        rounds_used = round_num
        proposed_entries, id_errors, b_to_t, explicitly_unassigned = _materialize_proposal(
            current_proposal,
            registry,
            booking_id_prefix=booking_id_prefix,
        )
        trial_sched = Schedule(entries=[*committed.entries, *proposed_entries])
        raw_violations = validate_schedule(world, trial_sched)
        compact_violations = [
            *id_errors,
            *[_format_violation_compact(v, registry, b_to_t) for v in raw_violations],
        ]
        violations_by_round.append(compact_violations)
        last_entries = proposed_entries
        last_unassigned = explicitly_unassigned

        if not compact_violations:
            # Check if every task got assigned or had no feasible candidates.
            if not explicitly_unassigned:
                _populate_trace(rounds_used=rounds_used)
                return AgentResult(
                    outcome=AgentOutcome.ASSIGN,
                    tasks=tasks,
                    bookings=[e.booking for e in proposed_entries],
                    trace_id=trace_id,
                )
            # Some tasks were left unassigned; if none of them had offered candidates, stop early.
            retryable_unassigned = explicitly_unassigned & registry.tasks_with_candidates
            if not retryable_unassigned or round_num == MAX_VALIDATOR_ROUNDS:
                break
            compact_violations = [
                f"{t_short} was left unassigned despite offered candidates; please assign it."
                for t_short in sorted(retryable_unassigned)
            ]

        if round_num < MAX_VALIDATOR_ROUNDS:
            feedback = (
                "Validation failed with these issues:\n"
                + "\n".join(f"- {item}" for item in compact_violations)
                + "\nReturn a corrected AssignProposalResponse using ONLY offered T#, H#, S# IDs."
            )
            messages = [
                *messages,
                {"role": "assistant", "content": current_proposal.model_dump_json()},
                {"role": "user", "content": feedback},
            ]
            corrected, retry_err = _structured_with_one_repair(
                client, messages, think=active_think, stats_acc=stats_acc
            )
            if corrected is None:
                # Keep previous best entries to extract valid subset below.
                violations_by_round.append([f"MODEL_OUTPUT_INVALID: {retry_err}"])
                break
            current_proposal = corrected

    # Still failing or partial after max rounds -> commit ONLY the valid subset, refuse the rest.
    valid_entries: list[ScheduledBooking] = list(committed.entries)
    committed_new_bookings: list[Booking] = []
    assigned_task_ids: set[str] = set()

    for entry in last_entries:
        trial = Schedule(entries=[*valid_entries, entry])
        if not validate_schedule(world, trial):
            valid_entries.append(entry)
            committed_new_bookings.append(entry.booking)
            assigned_task_ids.add(entry.booking.task_id)

    refused_task_ids = [t.id for t in tasks if t.id not in assigned_task_ids]
    _populate_trace(rounds_used=rounds_used)

    if not refused_task_ids and not last_unassigned:
        return AgentResult(
            outcome=AgentOutcome.ASSIGN,
            tasks=tasks,
            bookings=committed_new_bookings,
            trace_id=trace_id,
        )

    return AgentResult(
        outcome=AgentOutcome.REFUSE,
        tasks=tasks,
        bookings=committed_new_bookings,
        refusal_reason=(
            f"NO_VALID_ASSIGNMENT: could not validly assign task(s) {', '.join(refused_task_ids)}"
        ),
        trace_id=trace_id,
    )
