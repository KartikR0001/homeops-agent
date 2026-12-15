"""End-to-end HomeOps agent pipeline: understand -> expand -> assign -> approvals -> outbox.

Writes a JSON trace to traces/<trace_id>.json for every run and persists all
database rows for one request in a single atomic transaction.
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.orm import Session

from homeops.agent.approvals import apply_approval_gate
from homeops.agent.assign import DEFAULT_ASSIGN_PROMPT_PATH, assign_tasks
from homeops.agent.outbox import DEFAULT_OUTBOX_PROMPT_PATH, generate_outbox_messages
from homeops.agent.understand import DEFAULT_PROMPT_PATH, understand_request
from homeops.catalog import TaskCatalog, load_catalog
from homeops.constraints import Schedule, WorldState
from homeops.db import (
    AgentResultRow,
    ApprovalRequestRow,
    BookingRow,
    OutboxMessageRow,
    TaskRow,
)
from homeops.llm.client import LLMClient, load_llm_config
from homeops.models import AgentOutcome, AgentResult, Task
from homeops.solver.cpsat import assign_with_solver
from homeops.time_rules import WindowTooShortError, expand_intent

DEFAULT_TRACES_DIR = Path(__file__).resolve().parent.parent.parent / "traces"


def _persist_result_atomic(session: Session, result: AgentResult) -> None:
    """Persist all rows generated for a single request in one atomic transaction."""
    try:
        for task in result.tasks:
            session.merge(TaskRow.from_model(task))
        for booking in result.bookings:
            session.merge(BookingRow.from_model(booking))
        for approval in result.approvals:
            session.merge(ApprovalRequestRow.from_model(approval))
        for msg in result.messages:
            session.merge(OutboxMessageRow.from_model(msg))
        session.merge(AgentResultRow.from_model(result))
        session.commit()
    except Exception:
        session.rollback()
        raise


def _write_trace(traces_dir: Path, trace_id: str, payload: dict[str, Any]) -> Path:
    traces_dir.mkdir(parents=True, exist_ok=True)
    trace_path = traces_dir / f"{trace_id}.json"
    trace_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return trace_path


def run_agent(
    request_text: str,
    world: WorldState,
    week_start: date,
    client: LLMClient,
    use_validator: bool = True,
    *,
    household_id: str | None = None,
    existing_schedule: Schedule | None = None,
    session: Session | None = None,
    tool_mode: Literal["prefetch", "native"] | None = None,
    assigner: Literal["llm", "solver"] = "llm",
    solver_time_limit_s: float = 5.0,
    think: bool | None = None,
    catalog: TaskCatalog | None = None,
    traces_dir: Path = DEFAULT_TRACES_DIR,
    trace_id: str | None = None,
    reference_date: date | None = None,
) -> AgentResult:
    """Run understand -> expand -> assign -> approvals -> outbox and save trace JSON."""
    cfg = getattr(client, "config", None) or load_llm_config()
    active_mode: Literal["prefetch", "native"] = tool_mode or cfg.tool_mode
    active_catalog = catalog if catalog is not None else load_catalog()
    target_hh = household_id or (world.households[0].id if world.households else "HH1")
    tid = trace_id or f"trace_{uuid.uuid4().hex[:12]}"
    ref_date = reference_date if reference_date is not None else week_start
    req_tag = tid[-8:]

    steps_trace: list[dict[str, Any]] = []

    def _finalize(result: AgentResult) -> AgentResult:
        if session is not None:
            _persist_result_atomic(session, result)

        total_latency = round(sum(float(s.get("latency_ms", 0.0)) for s in steps_trace), 2)
        total_prompt_tok = sum(int(s.get("prompt_tokens", 0)) for s in steps_trace)
        total_output_tok = sum(int(s.get("output_tokens", 0)) for s in steps_trace)
        total_retries = sum(int(s.get("retries", 0)) for s in steps_trace)
        total_fallbacks = sum(int(s.get("fallback_count", 0)) for s in steps_trace)
        all_violations: list[str] = []
        for s in steps_trace:
            for round_v in s.get("violations_by_round", []):
                all_violations.extend(round_v)

        trace_doc: dict[str, Any] = {
            "trace_id": tid,
            "request_text": request_text,
            "household_id": target_hh,
            "week_start": week_start.isoformat(),
            "tool_mode": "cpsat" if assigner == "solver" else active_mode,
            "assigner": assigner,
            "use_validator": use_validator,
            "prompt_versions": {
                "understand": DEFAULT_PROMPT_PATH.name,
                "assign": DEFAULT_ASSIGN_PROMPT_PATH.name,
                "outbox": DEFAULT_OUTBOX_PROMPT_PATH.name,
            },
            "steps": steps_trace,
            "totals": {
                "outcome": result.outcome.value,
                "tasks": len(result.tasks),
                "bookings": len(result.bookings),
                "approvals": len(result.approvals),
                "messages": len(result.messages),
                "latency_ms": total_latency,
                "prompt_tokens": total_prompt_tok,
                "output_tokens": total_output_tok,
                "retries": total_retries,
                "fallbacks": total_fallbacks,
                "violations_count": len(all_violations),
            },
        }
        _write_trace(traces_dir, tid, trace_doc)
        return result

    # Step 1: Understand request
    understood = understand_request(
        request_text,
        world,
        ref_date,
        client,
        household_id=target_hh,
        catalog=active_catalog,
        think=think,
    )
    steps_trace.append(
        {
            "step": "understand",
            "prompt_version": DEFAULT_PROMPT_PATH.name,
            "action": understood.action,
            "outcome": understood.outcome.value,
            "normalized_text": understood.normalized_text,
            "intents_count": len(understood.intents),
            "invented_types": understood.invented_types,
            "latency_ms": understood.stats.latency_ms,
            "prompt_tokens": understood.stats.prompt_tokens,
            "output_tokens": understood.stats.output_tokens,
            "retries": understood.stats.retries,
            "valid_on_first_try": understood.stats.valid_on_first_try,
        }
    )

    if understood.outcome == AgentOutcome.CLARIFY:
        return _finalize(
            AgentResult(
                outcome=AgentOutcome.CLARIFY,
                clarifying_question=understood.clarifying_question,
                trace_id=tid,
            )
        )

    if understood.outcome == AgentOutcome.REFUSE:
        return _finalize(
            AgentResult(
                outcome=AgentOutcome.REFUSE,
                refusal_reason=understood.refusal_reason,
                trace_id=tid,
            )
        )

    # Step 2: Expand intents with request-scoped deterministic task IDs for week_start
    tasks: list[Task] = []
    try:
        for idx, intent in enumerate(understood.intents, start=1):
            tasks.extend(
                expand_intent(
                    intent,
                    week_start,
                    active_catalog,
                    household_id=target_hh,
                    source_request_id=f"REQ_{req_tag}",
                    task_id_prefix=f"T_{req_tag}_{idx}",
                )
            )
    except WindowTooShortError as exc:
        steps_trace.append({"step": "expand", "error": str(exc)})
        return _finalize(
            AgentResult(
                outcome=AgentOutcome.REFUSE,
                refusal_reason=str(exc),
                trace_id=tid,
            )
        )
    steps_trace.append({"step": "expand", "tasks_count": len(tasks)})

    # Step 3: Assign tasks (LLM agent or OR-Tools CP-SAT solver)
    if assigner == "solver":
        solver_res = assign_with_solver(
            tasks,
            world,
            existing_schedule,
            time_limit_s=solver_time_limit_s,
            booking_id_prefix=f"B_{req_tag}",
        )
        steps_trace.append(
            {
                "step": "assign",
                "assigner": "cpsat",
                "solver_status": solver_res.solver_status,
                "solve_time_ms": solver_res.solve_time_ms,
                "latency_ms": solver_res.solve_time_ms,
                "unassigned_task_ids": solver_res.unassigned_task_ids,
                "rounds_used": 0,
                "violations_by_round": [],
                "prompt_tokens": 0,
                "output_tokens": 0,
                "retries": 0,
            }
        )
        assign_res = AgentResult(
            outcome=solver_res.outcome,
            tasks=tasks,
            bookings=solver_res.bookings,
            refusal_reason=solver_res.refusal_reason,
            trace_id=tid,
        )
    else:
        assign_trace: dict[str, Any] = {"step": "assign"}
        assign_res = assign_tasks(
            tasks,
            world,
            client,
            use_validator=use_validator,
            existing_schedule=existing_schedule,
            tool_mode=active_mode,
            think=think,
            booking_id_prefix=f"B_{req_tag}",
            trace_id=tid,
            trace_sink=assign_trace,
        )
        steps_trace.append(assign_trace)

    # Step 4: Approval gate on all proposed/valid bookings
    gated_bookings, approvals = apply_approval_gate(
        assign_res.bookings,
        tasks,
        world,
        id_prefix=f"APR_{req_tag}",
    )
    steps_trace.append(
        {
            "step": "approvals",
            "pending_approvals": len(approvals),
            "reasons": [r for a in approvals for r in a.reasons],
        }
    )

    # Step 5: Outbox generation (non-thinking LLM + deterministic fact check / template fallback)
    outbox_trace: dict[str, Any] = {"step": "outbox"}
    messages = (
        generate_outbox_messages(
            gated_bookings,
            tasks,
            world,
            request_text,
            week_start,
            client,
            id_prefix=f"MSG_{req_tag}",
            trace_sink=outbox_trace,
        )
        if gated_bookings
        else []
    )
    steps_trace.append(outbox_trace)

    return _finalize(
        AgentResult(
            outcome=assign_res.outcome,
            tasks=tasks,
            bookings=gated_bookings,
            approvals=approvals,
            messages=messages,
            refusal_reason=assign_res.refusal_reason,
            trace_id=tid,
        )
    )
