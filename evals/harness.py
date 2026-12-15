"""Evaluation harness for HomeOps Agent (local Qwen3 8B + rules baseline).

Runs golden or synthetic scenario suites sequentially with:
- Single-source-of-truth validation via homeops.constraints (validate_schedule,
  continuity_rate, fairness, churn) and homeops.agent.outbox.check_message_facts.
- Incremental raw.jsonl persistence, --resume <run_id>, EVAL_MAX_MINUTES guard, and ETA.
- Full provenance config.json, mean/std summary.json, results.md, and failures.md.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import time as time_mod
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from evals.schema import (
    ClarifyTopic,
    EvalRunConfig,
    EvalScenario,
    ExpectedTask,
    InlineWorldSpec,
    ScenarioRunRecord,
)
from homeops.agent.approvals import approve, reject
from homeops.agent.assign import DEFAULT_ASSIGN_PROMPT_PATH
from homeops.agent.disruption import (
    DEFAULT_DISRUPTION_OUTBOX_PROMPT_PATH,
    DEFAULT_DISRUPTION_PROMPT_PATH,
    affected_bookings,
    handle_disruption,
)
from homeops.agent.outbox import DEFAULT_OUTBOX_PROMPT_PATH, check_message_facts
from homeops.agent.pipeline import run_agent
from homeops.agent.understand import DEFAULT_PROMPT_PATH
from homeops.baseline.pipeline import run_baseline
from homeops.constraints import (
    Schedule,
    ViolationCode,
    WorldState,
    churn,
    continuity_rate,
    fairness,
    validate_schedule,
)
from homeops.db import (
    ApprovalRequestRow,
    AssignmentHistoryRow,
    BookingRow,
    HelperRow,
    HouseholdRow,
    TaskRow,
    create_db_engine,
    create_session_factory,
    init_db,
)
from homeops.llm.client import (
    LLMClient,
    OllamaClient,
    OpenAICompatClient,
    load_llm_config,
)
from homeops.models import AgentOutcome, Task
from homeops.seed import seed_world
from homeops.time_rules import IST

REPO_ROOT = Path(__file__).resolve().parent.parent
GOLDEN_DIR = REPO_ROOT / "evals" / "scenarios" / "golden"
SYNTHETIC_DIR = REPO_ROOT / "evals" / "scenarios" / "synthetic"
RESULTS_ROOT = REPO_ROOT / "evals" / "results"
TRACES_ROOT = REPO_ROOT / "traces"


class VariantSpec(BaseModel):
    """Configuration for one evaluation row."""

    name: str
    kind: Literal["rules_only", "llm", "solver"]
    use_validator: bool = True
    tool_mode: Literal["prefetch", "native"] = "prefetch"
    think: bool = False
    deterministic: bool = False


VARIANT_SPECS: dict[str, VariantSpec] = {
    "rules_only": VariantSpec(
        name="rules_only",
        kind="rules_only",
        use_validator=True,
        deterministic=True,
    ),
    "llm_agent": VariantSpec(
        name="llm_agent",
        kind="llm",
        use_validator=False,
        tool_mode="prefetch",
        think=False,
    ),
    "llm_validator": VariantSpec(
        name="llm_validator",
        kind="llm",
        use_validator=True,
        tool_mode="prefetch",
        think=False,
    ),
    "llm_validator_native": VariantSpec(
        name="llm_validator_native",
        kind="llm",
        use_validator=True,
        tool_mode="native",
        think=False,
    ),
    "llm_validator_think": VariantSpec(
        name="llm_validator_think",
        kind="llm",
        use_validator=True,
        tool_mode="prefetch",
        think=True,
    ),
    "llm_solver": VariantSpec(
        name="llm_solver",
        kind="solver",
        use_validator=True,
        tool_mode="prefetch",
        think=False,
    ),
}

DEFAULT_GOLDEN_VARIANTS: tuple[str, ...] = (
    "rules_only",
    "llm_agent",
    "llm_validator",
    "llm_validator_native",
    "llm_validator_think",
    "llm_solver",
)
DEFAULT_SYNTHETIC_VARIANTS: tuple[str, ...] = (
    "rules_only",
    "llm_agent",
    "llm_validator",
    "llm_solver",
)


def load_scenarios(
    suite: Literal["golden", "synthetic"], limit: int | None = None
) -> list[EvalScenario]:
    """Load and validate all scenario JSON files for a suite."""
    directory = GOLDEN_DIR if suite == "golden" else SYNTHETIC_DIR
    files = sorted(directory.glob("*.json"))
    scenarios = [EvalScenario.model_validate_json(p.read_text(encoding="utf-8")) for p in files]
    if limit is not None:
        scenarios = scenarios[:limit]
    return scenarios


def _build_world_and_schedule(
    scenario: EvalScenario,
    session: Session,
) -> tuple[WorldState, Schedule]:
    if isinstance(scenario.world, str):
        seed_num = int(scenario.world.split(":", 1)[1])
        seeded = seed_world(session, week_start=scenario.week_start, seed=seed_num)
        world = WorldState(
            helpers=seeded.helpers,
            households=seeded.households,
            history=seeded.history,
        )
        sched = Schedule.from_bookings_and_tasks(seeded.bookings, seeded.tasks)
        return world, sched

    spec: InlineWorldSpec = scenario.world
    for h in spec.helpers:
        session.add(HelperRow.from_model(h))
    for hh in spec.households:
        session.add(HouseholdRow.from_model(hh))
    for hist in spec.history:
        session.add(AssignmentHistoryRow.from_model(hist))
    for t in spec.tasks:
        session.add(TaskRow.from_model(t))
    for b in spec.bookings:
        session.add(BookingRow.from_model(b))
    session.commit()

    world = WorldState(
        helpers=list(spec.helpers),
        households=list(spec.households),
        history=list(spec.history),
    )
    sched = Schedule.from_bookings_and_tasks(list(spec.bookings), list(spec.tasks))
    return world, sched


def _load_schedule_from_db(session: Session) -> Schedule:
    tasks = [r.to_model() for r in session.scalars(select(TaskRow)).all()]
    bookings = [r.to_model() for r in session.scalars(select(BookingRow)).all()]
    return Schedule.from_bookings_and_tasks(bookings, tasks)


def _task_matches_expected(pred: Task, exp: ExpectedTask) -> bool:
    if pred.type != exp.type:
        return False
    w_start = pred.window_start.astimezone(IST)
    w_end = pred.window_end.astimezone(IST)
    pred_day = w_start.strftime("%A").lower()
    if pred_day != exp.day.lower():
        return False
    pred_window = f"{w_start.strftime('%H:%M')}-{w_end.strftime('%H:%M')}"
    if pred_window != exp.window:
        return False
    if abs(pred.duration_min - exp.duration_min) > 15:
        return False
    return not (exp.people_count is not None and pred.people_count != exp.people_count)


def _extraction_prf(
    predicted: list[Task],
    expected: list[ExpectedTask],
) -> tuple[float, float, float]:
    if not expected and not predicted:
        return 1.0, 1.0, 1.0
    if not expected or not predicted:
        return 0.0, 0.0, 0.0
    used_pred: set[int] = set()
    tp = 0
    for exp in expected:
        for idx, pred in enumerate(predicted):
            if idx not in used_pred and _task_matches_expected(pred, exp):
                used_pred.add(idx)
                tp += 1
                break
    prec = tp / len(predicted)
    rec = tp / len(expected)
    f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return round(prec, 4), round(rec, 4), round(f1, 4)


_DAY_TOPIC_RE = re.compile(
    r"\b(day|days|weekday|weekdays|which\s+day|monday|tuesday|wednesday|thursday|"
    r"friday|saturday|sunday|date|din|kab)\b",
    re.IGNORECASE,
)
_TIME_TOPIC_RE = re.compile(
    r"\b(time|morning|afternoon|evening|hour|slot|when|am|pm|baje|subah|shaam)\b",
    re.IGNORECASE,
)
_HELPER_TOPIC_RE = re.compile(
    r"(priya\s+s.*priya\s+k|priya\s+k.*priya\s+s|which\s+helper|multiple\s+helpers|full\s+name)",
    re.IGNORECASE,
)


def _clarify_topic_matches(question: str | None, topic: ClarifyTopic | None) -> bool:
    if not question or not question.strip():
        return False
    if topic is None:
        return True
    if topic == "day":
        return bool(_DAY_TOPIC_RE.search(question))
    if topic == "time":
        return bool(_TIME_TOPIC_RE.search(question))
    if topic == "day_or_time":
        return bool(_DAY_TOPIC_RE.search(question) or _TIME_TOPIC_RE.search(question))
    if topic == "helper_identity":
        return bool(_HELPER_TOPIC_RE.search(question))
    if topic == "household":
        return bool(re.search(r"\b(household|home|family|flat)\b", question, re.IGNORECASE))
    if topic == "task_type":
        return bool(re.search(r"\b(service|task|chore|which)\b", question, re.IGNORECASE))
    if topic == "delay":
        return bool(re.search(r"\b(minutes?|how\s+late|long|delay)\b", question, re.IGNORECASE))
    return True


def _read_trace_telemetry(trace_path: Path) -> dict[str, Any]:
    if not trace_path.exists():
        return {}
    try:
        return dict(json.loads(trace_path.read_text(encoding="utf-8")))
    except Exception:
        return {}


def evaluate_scenario(
    scenario: EvalScenario,
    variant: VariantSpec,
    run_id: str,
    run_idx: int,
    client: LLMClient | None,
    *,
    suite: Literal["golden", "synthetic"],
    traces_dir: Path,
) -> ScenarioRunRecord:
    """Execute one scenario end-to-end under a given variant and score all metrics."""
    eng = create_db_engine("sqlite:///:memory:")
    init_db(eng)
    sf = create_session_factory(eng)

    trace_ids: list[str] = []
    trace_paths: list[str] = []
    actual_outcomes: list[str] = []
    predicted_request_tasks: list[Task] = []
    actual_approval_codes: list[str] = []
    failures: list[str] = []

    t0_wall = time_mod.perf_counter()
    total_prompt_tok = 0
    total_output_tok = 0
    total_retries = 0
    first_try_flags: list[bool] = []
    validator_rounds_max = 0
    messages_checked = 0
    messages_fact_passed = 0
    messages_fallback_count = 0

    disruption_applicable = False
    affected_exact: bool | None = None
    churn_count: int | None = None
    actual_summary_parts: list[str] = []
    last_clarify_q: str | None = None

    with sf() as session:
        world, current_schedule = _build_world_and_schedule(scenario, session)
        before_disruption_schedule = current_schedule
        pending_approval_ids: list[str] = []

        for step_idx, step in enumerate(scenario.steps, start=1):
            tid = f"{run_id}_{variant.name}_r{run_idx}_{scenario.id}_s{step_idx}"
            t_path = traces_dir / f"{tid}.json"

            if step.type == "request":
                hh_id = step.household_id or world.households[0].id
                if variant.kind == "rules_only":
                    res = run_baseline(
                        step.text,
                        world,
                        scenario.week_start,
                        household_id=hh_id,
                        existing_schedule=current_schedule,
                        source_request_id=f"REQ_{scenario.id}_{step_idx}",
                        trace_id=tid,
                    )
                    # Persist baseline results so multi-step scenarios see Step 1's bookings.
                    for t in res.tasks:
                        session.merge(TaskRow.from_model(t))
                    for b in res.bookings:
                        session.merge(BookingRow.from_model(b))
                    for a in res.approvals:
                        session.merge(ApprovalRequestRow.from_model(a))
                    session.commit()
                    traces_dir.mkdir(parents=True, exist_ok=True)
                    t_path.write_text(
                        json.dumps(
                            {
                                "trace_id": tid,
                                "variant": "rules_only",
                                "request_text": step.text,
                                "outcome": res.outcome.value,
                                "refusal_reason": res.refusal_reason,
                                "tasks": len(res.tasks),
                                "bookings": len(res.bookings),
                            },
                            indent=2,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                else:
                    assert client is not None
                    try:
                        res = run_agent(
                            step.text,
                            world,
                            scenario.week_start,
                            client,
                            use_validator=variant.use_validator,
                            household_id=hh_id,
                            existing_schedule=current_schedule,
                            session=session,
                            tool_mode=variant.tool_mode,
                            assigner="solver" if variant.kind == "solver" else "llm",
                            think=variant.think,
                            traces_dir=traces_dir,
                            trace_id=tid,
                            reference_date=step.at.astimezone(IST).date(),
                        )
                    except httpx.HTTPError as exc:
                        from homeops.models import AgentResult

                        res = AgentResult(
                            outcome=AgentOutcome.REFUSE,
                            refusal_reason=f"LLM_HTTP_ERROR: {type(exc).__name__}: {exc}",
                            trace_id=tid,
                        )
                        failures.append(f"http_error(s{step_idx}): {type(exc).__name__}")
                    td = _read_trace_telemetry(t_path)
                    totals = td.get("totals", {})
                    total_prompt_tok += int(totals.get("prompt_tokens", 0))
                    total_output_tok += int(totals.get("output_tokens", 0))
                    total_retries += int(totals.get("retries", 0))
                    messages_fallback_count += int(totals.get("fallbacks", 0))
                    for st_doc in td.get("steps", []):
                        if st_doc.get("step") == "understand" and "valid_on_first_try" in st_doc:
                            first_try_flags.append(bool(st_doc["valid_on_first_try"]))
                        if st_doc.get("step") == "assign":
                            validator_rounds_max = max(
                                validator_rounds_max, int(st_doc.get("rounds_used", 0))
                            )

                trace_ids.append(tid)
                trace_paths.append(str(t_path))
                actual_outcomes.append(res.outcome.value)
                if res.outcome == AgentOutcome.ASSIGN:
                    predicted_request_tasks.extend(res.tasks)
                if res.clarifying_question:
                    last_clarify_q = res.clarifying_question
                for a in res.approvals:
                    actual_approval_codes.extend(a.reasons)
                    pending_approval_ids.append(a.id)

                # Fact-check generated outbox messages against the step's bookings.
                for msg in res.messages:
                    rel_bks = [b for b in res.bookings if b.id in set(msg.related_booking_ids)]
                    messages_checked += 1
                    if check_message_facts(msg.text, rel_bks, world).ok:
                        messages_fact_passed += 1

                current_schedule = _load_schedule_from_db(session)
                actual_summary_parts.append(
                    f"s{step_idx}:req->{res.outcome.value}(bks={len(res.bookings)})"
                )

            elif step.type == "disruption":
                disruption_applicable = True
                before_disruption_schedule = current_schedule
                if variant.kind == "rules_only":
                    actual_outcomes.append(AgentOutcome.REFUSE.value)
                    affected_exact = not scenario.expected.affected_booking_refs
                    churn_count = 0
                    trace_ids.append(tid)
                    traces_dir.mkdir(parents=True, exist_ok=True)
                    t_path.write_text(
                        json.dumps(
                            {
                                "trace_id": tid,
                                "variant": "rules_only",
                                "disruption_text": step.text,
                                "outcome": "REFUSE",
                                "refusal_reason": "UNSUPPORTED_DISRUPTION",
                            },
                            indent=2,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                    trace_paths.append(str(t_path))
                    actual_summary_parts.append(f"s{step_idx}:dis->REFUSE(baseline)")
                else:
                    assert client is not None
                    try:
                        parsed, dis_res = handle_disruption(
                            step.text,
                            world,
                            before_disruption_schedule,
                            step.at,
                            client,
                            session=session,
                            use_solver=(variant.kind == "solver"),
                            think=variant.think,
                            trace_id=tid,
                            traces_dir=traces_dir,
                        )
                    except httpx.HTTPError as exc:
                        from homeops.agent.disruption import DisruptionParseResult
                        from homeops.llm.client import CallStats
                        from homeops.models import AgentResult

                        parsed = DisruptionParseResult(
                            outcome=AgentOutcome.REFUSE,
                            refusal_reason=f"LLM_HTTP_ERROR: {type(exc).__name__}",
                            stats=CallStats(
                                latency_ms=0.0,
                                prompt_tokens=0,
                                output_tokens=0,
                                think=variant.think,
                                valid_on_first_try=False,
                            ),
                        )
                        dis_res = AgentResult(
                            outcome=AgentOutcome.REFUSE,
                            refusal_reason=f"LLM_HTTP_ERROR: {type(exc).__name__}",
                            trace_id=tid,
                        )
                        failures.append(f"http_error(s{step_idx}): {type(exc).__name__}")
                    total_prompt_tok += parsed.stats.prompt_tokens
                    total_output_tok += parsed.stats.output_tokens
                    total_retries += parsed.stats.retries
                    first_try_flags.append(parsed.stats.valid_on_first_try)

                    if t_path.exists():
                        td = _read_trace_telemetry(t_path)
                        ob = td.get("outbox", {})
                        total_prompt_tok += int(ob.get("prompt_tokens", 0))
                        total_output_tok += int(ob.get("output_tokens", 0))
                        messages_fallback_count += int(ob.get("fallback_count", 0))
                    else:
                        traces_dir.mkdir(parents=True, exist_ok=True)
                        t_path.write_text(
                            json.dumps(
                                {
                                    "trace_id": tid,
                                    "disruption_text": step.text,
                                    "outcome": dis_res.outcome.value,
                                    "clarifying_question": dis_res.clarifying_question,
                                    "refusal_reason": dis_res.refusal_reason,
                                },
                                indent=2,
                            )
                            + "\n",
                            encoding="utf-8",
                        )

                    trace_ids.append(tid)
                    trace_paths.append(str(t_path))
                    actual_outcomes.append(dis_res.outcome.value)
                    if dis_res.clarifying_question:
                        last_clarify_q = dis_res.clarifying_question
                    for a in dis_res.approvals:
                        actual_approval_codes.extend(a.reasons)
                        pending_approval_ids.append(a.id)

                    if parsed.disruption is not None:
                        actual_aff = affected_bookings(
                            parsed.disruption, before_disruption_schedule
                        )
                        if scenario.expected.affected_booking_refs is not None:
                            affected_exact = actual_aff == set(
                                scenario.expected.affected_booking_refs
                            )
                        after_dis = Schedule.from_bookings_and_tasks(
                            dis_res.bookings, dis_res.tasks
                        )
                        churn_count = churn(before_disruption_schedule, after_dis, actual_aff)
                        allowed_hids = (
                            {parsed.disruption.helper_id} if parsed.disruption.helper_id else set()
                        )
                        for msg in dis_res.messages:
                            rel_bks = [
                                b for b in dis_res.bookings if b.id in set(msg.related_booking_ids)
                            ]
                            messages_checked += 1
                            if rel_bks:
                                if check_message_facts(
                                    msg.text,
                                    rel_bks,
                                    world,
                                    allowed_mentioned_helper_ids=allowed_hids,
                                ).ok:
                                    messages_fact_passed += 1
                            else:
                                # Honest drop/cancel message with 0 active bookings.
                                messages_fact_passed += 1
                        current_schedule = _load_schedule_from_db(session)
                    elif scenario.expected.affected_booking_refs is not None:
                        affected_exact = False

                    actual_summary_parts.append(f"s{step_idx}:dis->{dis_res.outcome.value}")

            elif step.type == "approve" and step.approval_index < len(pending_approval_ids):
                approve(session, pending_approval_ids[step.approval_index])
                current_schedule = _load_schedule_from_db(session)
            elif step.type == "reject" and step.approval_index < len(pending_approval_ids):
                reject(session, pending_approval_ids[step.approval_index])
                current_schedule = _load_schedule_from_db(session)

        # Single source of truth: validate final schedule via homeops.constraints!
        final_schedule = _load_schedule_from_db(session)
        violations = validate_schedule(world, final_schedule)
        violation_codes = sorted({v.code.value for v in violations})
        schedule_valid = len(violations) == 0
        double_booking = any(v.code == ViolationCode.OVERLAP for v in violations)

        cont_rate: float | None = None
        fair_ratio: float | None = None
        if final_schedule.active_entries():
            cont_rate = round(continuity_rate(world, final_schedule), 4)
            f_metrics = fairness(world, final_schedule)
            fair_ratio = f_metrics.max_min_ratio

    latency_ms = round((time_mod.perf_counter() - t0_wall) * 1000.0, 2)

    # Score against scenario.expected
    expected_outcomes = [o.value for o in scenario.expected.outcomes_list()]
    outcome_correct = actual_outcomes == expected_outcomes
    if not outcome_correct:
        failures.append(f"outcome: expected={expected_outcomes}, actual={actual_outcomes}")

    # Extraction P/R/F1 (applicable when expected.tasks is non-empty)
    ext_applicable = len(scenario.expected.tasks) > 0
    ext_p: float | None = None
    ext_r: float | None = None
    ext_f1: float | None = None
    if ext_applicable:
        ext_p, ext_r, ext_f1 = _extraction_prf(predicted_request_tasks, scenario.expected.tasks)
        if ext_f1 < 1.0:
            failures.append(
                f"extraction_f1={ext_f1:.2f} (P={ext_p:.2f}, R={ext_r:.2f}; "
                f"exp {len(scenario.expected.tasks)} tasks, got {len(predicted_request_tasks)})"
            )

    # Refusal / Clarify flags (evaluated on final step outcome)
    exp_last = expected_outcomes[-1]
    act_last = actual_outcomes[-1] if actual_outcomes else ""
    refusal_expected = exp_last == AgentOutcome.REFUSE.value
    refusal_actual = act_last == AgentOutcome.REFUSE.value
    clarify_expected = exp_last == AgentOutcome.CLARIFY.value
    clarify_actual = act_last == AgentOutcome.CLARIFY.value

    clarify_topic_ok: bool | None = None
    if clarify_expected:
        clarify_topic_ok = clarify_actual and _clarify_topic_matches(
            last_clarify_q, scenario.expected.clarify_topic
        )
        if not clarify_topic_ok:
            failures.append(
                f"clarify_topic({scenario.expected.clarify_topic}): "
                f"actual_outcome={act_last}, question={last_clarify_q!r}"
            )

    if not schedule_valid:
        failures.append(f"schedule_violations: {violation_codes}")

    if (
        disruption_applicable
        and scenario.expected.affected_booking_refs is not None
        and affected_exact is False
    ):
        failures.append(
            f"affected_bookings mismatch (expected {scenario.expected.affected_booking_refs})"
        )
    if churn_count is not None and churn_count != 0:
        failures.append(f"churn={churn_count} (expected 0)")

    # Approval gate check (expected rule codes must appear)
    exp_apr_set = set(scenario.expected.must_require_approval)
    act_apr_set = set(actual_approval_codes)
    missing_apr = sorted(exp_apr_set - act_apr_set)
    if missing_apr:
        failures.append(
            f"missing_approvals: expected {sorted(exp_apr_set)}, got {sorted(act_apr_set)}"
        )

    if messages_checked > 0 and messages_fact_passed < messages_checked:
        failures.append(f"outbox_fact_check: {messages_fact_passed}/{messages_checked} passed")

    valid_first_try: bool | None = (
        all(first_try_flags)
        if first_try_flags
        else (True if variant.kind == "rules_only" else None)
    )

    return ScenarioRunRecord(
        run_id=run_id,
        suite=suite,
        variant=variant.name,
        run_idx=run_idx,
        scenario_id=scenario.id,
        category=scenario.category,
        passed=len(failures) == 0,
        trace_ids=trace_ids,
        trace_paths=trace_paths,
        expected_outcomes=expected_outcomes,
        actual_outcomes=actual_outcomes,
        outcome_correct=outcome_correct,
        extraction_applicable=ext_applicable,
        extraction_precision=ext_p,
        extraction_recall=ext_r,
        extraction_f1=ext_f1,
        refusal_expected=refusal_expected,
        refusal_actual=refusal_actual,
        clarify_expected=clarify_expected,
        clarify_actual=clarify_actual,
        clarify_topic_ok=clarify_topic_ok,
        schedule_checked=True,
        schedule_valid=schedule_valid,
        violation_codes=violation_codes,
        double_booking=double_booking,
        disruption_applicable=disruption_applicable,
        affected_exact=affected_exact,
        churn_count=churn_count,
        continuity_rate=cont_rate,
        fairness_max_min_ratio=fair_ratio,
        approval_expected_codes=sorted(exp_apr_set),
        approval_actual_codes=sorted(act_apr_set),
        messages_checked=messages_checked,
        messages_fact_passed=messages_fact_passed,
        messages_fallback_count=messages_fallback_count,
        valid_on_first_try=valid_first_try,
        repaired=total_retries > 0,
        validator_rounds=validator_rounds_max,
        latency_ms=latency_ms,
        prompt_tokens=total_prompt_tok,
        output_tokens=total_output_tok,
        failures=failures,
        actual_summary="; ".join(actual_summary_parts),
    )


def _percentile(vals: list[float], pct: float) -> float:
    if not vals:
        return 0.0
    ordered = sorted(vals)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (idx - lo) * (ordered[hi] - ordered[lo])


def _mean_std(vals: list[float]) -> dict[str, float]:
    if not vals:
        return {"mean": 0.0, "std": 0.0}
    return {
        "mean": round(statistics.mean(vals), 4),
        "std": round(statistics.pstdev(vals), 4) if len(vals) > 1 else 0.0,
    }


def _compute_run_metrics(records: list[ScenarioRunRecord]) -> dict[str, float | None]:
    n = len(records)
    if n == 0:
        return {}

    ext_recs = [r for r in records if r.extraction_applicable and r.extraction_f1 is not None]
    ext_p = statistics.mean([r.extraction_precision or 0.0 for r in ext_recs]) if ext_recs else 0.0
    ext_r = statistics.mean([r.extraction_recall or 0.0 for r in ext_recs]) if ext_recs else 0.0
    ext_f1 = statistics.mean([r.extraction_f1 or 0.0 for r in ext_recs]) if ext_recs else 0.0

    outcome_acc = sum(1 for r in records if r.outcome_correct) / n

    ref_tp = sum(1 for r in records if r.refusal_expected and r.refusal_actual)
    ref_fp = sum(1 for r in records if not r.refusal_expected and r.refusal_actual)
    ref_fn = sum(1 for r in records if r.refusal_expected and not r.refusal_actual)
    ref_prec = ref_tp / (ref_tp + ref_fp) if (ref_tp + ref_fp) > 0 else 1.0
    ref_rec = ref_tp / (ref_tp + ref_fn) if (ref_tp + ref_fn) > 0 else 1.0

    clar_recs = [r for r in records if r.clarify_expected]
    clar_acc = (
        sum(1 for r in clar_recs if r.clarify_topic_ok) / len(clar_recs) if clar_recs else 1.0
    )

    validity_rate = sum(1 for r in records if r.schedule_valid) / n
    double_book_rate = sum(1 for r in records if r.double_booking) / n

    churn_vals = [float(r.churn_count) for r in records if r.churn_count is not None]
    churn_mean = statistics.mean(churn_vals) if churn_vals else 0.0

    cont_vals = [r.continuity_rate for r in records if r.continuity_rate is not None]
    cont_mean = statistics.mean(cont_vals) if cont_vals else 0.0

    fair_vals = [r.fairness_max_min_ratio for r in records if r.fairness_max_min_ratio is not None]
    fair_mean: float | None = statistics.mean(fair_vals) if fair_vals else None

    # Approval-gate precision and recall over (scenario, rule_code) pairs
    apr_tp = 0
    apr_fp = 0
    apr_fn = 0
    for r in records:
        exp_s = set(r.approval_expected_codes)
        act_s = set(r.approval_actual_codes)
        apr_tp += len(exp_s & act_s)
        apr_fp += len(act_s - exp_s)
        apr_fn += len(exp_s - act_s)
    apr_prec = apr_tp / (apr_tp + apr_fp) if (apr_tp + apr_fp) > 0 else 1.0
    apr_rec = apr_tp / (apr_tp + apr_fn) if (apr_tp + apr_fn) > 0 else 1.0

    tot_msgs = sum(r.messages_checked for r in records)
    tot_fact_ok = sum(r.messages_fact_passed for r in records)
    tot_fallbacks = sum(r.messages_fallback_count for r in records)
    msg_fact_rate = (tot_fact_ok / tot_msgs) if tot_msgs > 0 else 1.0
    fallback_rate = (tot_fallbacks / tot_msgs) if tot_msgs > 0 else 0.0

    ft_recs = [r for r in records if r.valid_on_first_try is not None]
    valid_first = sum(1 for r in ft_recs if r.valid_on_first_try) / len(ft_recs) if ft_recs else 1.0
    repair_rate = sum(1 for r in records if r.repaired) / n
    val_rounds = statistics.mean([float(r.validator_rounds) for r in records])

    lats = [r.latency_ms for r in records]
    toks = [float(r.prompt_tokens + r.output_tokens) for r in records]

    return {
        "pass_rate": sum(1 for r in records if r.passed) / n,
        "extraction_precision": ext_p,
        "extraction_recall": ext_r,
        "extraction_f1": ext_f1,
        "outcome_accuracy": outcome_acc,
        "refusal_precision": ref_prec,
        "refusal_recall": ref_rec,
        "clarify_accuracy": clar_acc,
        "validity_rate": validity_rate,
        "double_booking_rate": double_book_rate,
        "disruption_churn": churn_mean,
        "continuity_rate": cont_mean,
        "fairness_max_min_ratio": fair_mean,
        "approval_recall": apr_rec,
        "approval_precision": apr_prec,
        "message_fact_pass_rate": msg_fact_rate,
        "template_fallback_rate": fallback_rate,
        "valid_first_try_rate": valid_first,
        "repair_rate": repair_rate,
        "validator_rounds": val_rounds,
        "p50_latency_ms": _percentile(lats, 50.0),
        "p95_latency_ms": _percentile(lats, 95.0),
        "tokens_per_scenario": statistics.mean(toks),
        "api_cost_inr": 0.0,
    }


def summarize_records(
    records: list[ScenarioRunRecord],
    variants_order: list[str],
    *,
    checker_agreement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate raw scenario records into mean and std per variant across k runs."""
    by_variant_run: dict[str, dict[int, list[ScenarioRunRecord]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for rec in records:
        by_variant_run[rec.variant][rec.run_idx].append(rec)

    variant_summaries: list[dict[str, Any]] = []
    metric_keys = [
        "pass_rate",
        "extraction_precision",
        "extraction_recall",
        "extraction_f1",
        "outcome_accuracy",
        "refusal_precision",
        "refusal_recall",
        "clarify_accuracy",
        "validity_rate",
        "double_booking_rate",
        "disruption_churn",
        "continuity_rate",
        "fairness_max_min_ratio",
        "approval_recall",
        "approval_precision",
        "message_fact_pass_rate",
        "template_fallback_rate",
        "valid_first_try_rate",
        "repair_rate",
        "validator_rounds",
        "p50_latency_ms",
        "p95_latency_ms",
        "tokens_per_scenario",
        "api_cost_inr",
    ]

    for vname in variants_order:
        runs_map = by_variant_run.get(vname, {})
        if not runs_map:
            continue
        per_run_metrics = [_compute_run_metrics(runs_map[r_idx]) for r_idx in sorted(runs_map)]
        agg: dict[str, dict[str, float] | None] = {}
        for key in metric_keys:
            vals = [float(v) for m in per_run_metrics if (v := m.get(key)) is not None]
            agg[key] = _mean_std(vals) if vals else None
        variant_summaries.append(
            {
                "variant": vname,
                "runs_completed": len(per_run_metrics),
                "scenarios_per_run": [len(runs_map[r_idx]) for r_idx in sorted(runs_map)],
                "metrics": agg,
            }
        )

    return {
        "total_records": len(records),
        "variants": variant_summaries,
        "checker_agreement": checker_agreement,
    }


def _fmt_pct_ms(stat: dict[str, float] | None) -> str:
    if stat is None:
        return "n/a"
    if stat["std"] == 0.0:
        return f"{stat['mean'] * 100:.1f}%"
    return f"{stat['mean'] * 100:.1f}% ± {stat['std'] * 100:.1f}%"


def _fmt_num(stat: dict[str, float] | None, decimals: int = 2) -> str:
    if stat is None:
        return "n/a"
    if stat["std"] == 0.0:
        return f"{stat['mean']:.{decimals}f}"
    return f"{stat['mean']:.{decimals}f} ± {stat['std']:.{decimals}f}"


def render_results_markdown(
    config: EvalRunConfig,
    summary: dict[str, Any],
) -> str:
    """Render evals/results/<run_id>/results.md from measured summary.json."""
    lines = [
        f"# HomeOps Eval Results (`{config.suite}`, run `{config.run_id}`)",
        "",
        (
            f"- Model: `{config.model_tag}` ({config.quantization}), "
            f"`num_ctx={config.num_ctx}`, API cost: ₹0"
        ),
        (
            f"- Machine: {config.machine_chip}, {config.ram_gb:.0f} GB RAM, "
            f"Ollama `{config.ollama_version}`"
        ),
        (
            f"- Runs: `k={config.k}` (`rules_only` `k=1`), seed `{config.seed}`, "
            f"git `{config.git_commit}`"
        ),
    ]
    ca = summary.get("checker_agreement")
    if isinstance(ca, dict) and ca.get("labeled_count"):
        lines.append(
            f"- Checker audit agreement: **{ca['agreement_rate'] * 100:.1f}%** "
            f"({ca['agreements']}/{ca['labeled_count']} human-labeled outputs, "
            f"Cohen's κ={ca['cohens_kappa']:.2f})"
        )
    else:
        lines.append(
            "- Checker audit agreement: pending "
            "(`scripts/sample_for_review.py` -> `scripts/checker_agreement.py`)"
        )

    lines.extend(
        [
            "",
            "## Core Quality & Safety",
            "",
            (
                "| Variant | k | Outcome Acc | Extract F1 (P / R) | Refusal P / R | Clarify Acc "
                "| Valid Rate | Double-Book | Churn | Continuity | Fairness (max/min) |"
            ),
            (
                "| :--- | :---: | :---: | :---: | :---: | :---: "
                "| :---: | :---: | :---: | :---: | :---: |"
            ),
        ]
    )

    for v in summary.get("variants", []):
        m = v["metrics"]
        ext_cell = (
            f"{_fmt_pct_ms(m['extraction_f1'])} "
            f"({_fmt_pct_ms(m['extraction_precision'])} / {_fmt_pct_ms(m['extraction_recall'])})"
        )
        lines.append(
            f"| **{v['variant']}** | {v['runs_completed']} "
            f"| {_fmt_pct_ms(m['outcome_accuracy'])} "
            f"| {ext_cell} "
            f"| {_fmt_pct_ms(m['refusal_precision'])} / {_fmt_pct_ms(m['refusal_recall'])} "
            f"| {_fmt_pct_ms(m['clarify_accuracy'])} "
            f"| {_fmt_pct_ms(m['validity_rate'])} "
            f"| {_fmt_pct_ms(m['double_booking_rate'])} "
            f"| {_fmt_num(m['disruption_churn'], 2)} "
            f"| {_fmt_pct_ms(m['continuity_rate'])} "
            f"| {_fmt_num(m['fairness_max_min_ratio'], 2)} |"
        )

    lines.extend(
        [
            "",
            "## Approvals, Outbox, Reliability & Speed",
            "",
            (
                "| Variant | Approval R / P | Msg Fact Pass | Template Fallback "
                "| Valid 1st Try | Repair Rate | Val Rounds | p50 ms | p95 ms | Tokens / Scen |"
            ),
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )

    for v in summary.get("variants", []):
        m = v["metrics"]
        lines.append(
            f"| **{v['variant']}** "
            f"| {_fmt_pct_ms(m['approval_recall'])} / {_fmt_pct_ms(m['approval_precision'])} "
            f"| {_fmt_pct_ms(m['message_fact_pass_rate'])} "
            f"| {_fmt_pct_ms(m['template_fallback_rate'])} "
            f"| {_fmt_pct_ms(m['valid_first_try_rate'])} "
            f"| {_fmt_pct_ms(m['repair_rate'])} "
            f"| {_fmt_num(m['validator_rounds'], 2)} "
            f"| {_fmt_num(m['p50_latency_ms'], 0)} "
            f"| {_fmt_num(m['p95_latency_ms'], 0)} "
            f"| {_fmt_num(m['tokens_per_scenario'], 0)} |"
        )

    lines.append("")
    return "\n".join(lines)


def render_failures_markdown(records: list[ScenarioRunRecord]) -> str:
    """Render every failed check with scenario ID, expected vs actual, and trace path."""
    failed = [r for r in records if not r.passed]
    lines = [
        f"# Eval Failures ({len(failed)} failed scenario runs out of {len(records)})",
        "",
    ]
    if not failed:
        lines.append("No failed checks.")
        lines.append("")
        return "\n".join(lines)

    lines.append("| Scenario | Variant | Run | Expected | Actual | Failed Checks | Trace |")
    lines.append("| :--- | :--- | :---: | :--- | :--- | :--- | :--- |")
    for r in failed:
        trace_ref = r.trace_paths[0] if r.trace_paths else "n/a"
        checks = "; ".join(r.failures).replace("|", "/")
        lines.append(
            f"| `{r.scenario_id}` | `{r.variant}` | {r.run_idx} "
            f"| `{r.expected_outcomes}` | `{r.actual_outcomes}` "
            f"| {checks} | `{trace_ref}` |"
        )
    lines.append("")
    return "\n".join(lines)


def _prompt_version_hashes() -> dict[str, str]:
    files = {
        "understand": DEFAULT_PROMPT_PATH,
        "assign": DEFAULT_ASSIGN_PROMPT_PATH,
        "outbox": DEFAULT_OUTBOX_PROMPT_PATH,
        "disruption": DEFAULT_DISRUPTION_PROMPT_PATH,
        "disruption_outbox": DEFAULT_DISRUPTION_OUTBOX_PROMPT_PATH,
    }
    out: dict[str, str] = {}
    for k, path in files.items():
        if path.exists():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:8]
            out[k] = f"{path.name}@{digest}"
    return out


def _collect_machine_and_ollama_info(
    base_url: str, model_tag: str
) -> tuple[str, str, str, float, str]:
    git_commit = "uninitialized"
    with contextlib.suppress(Exception):
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            git_commit = proc.stdout.strip()

    ollama_version = "unknown"
    quantization = "unknown"
    with contextlib.suppress(Exception):
        v_resp = httpx.get(f"{base_url.rstrip('/')}/api/version", timeout=3.0)
        if v_resp.status_code == 200:
            ollama_version = str(v_resp.json().get("version", "unknown"))
    with contextlib.suppress(Exception):
        s_resp = httpx.post(
            f"{base_url.rstrip('/')}/api/show",
            json={"name": model_tag},
            timeout=5.0,
        )
        if s_resp.status_code == 200:
            quantization = str(
                s_resp.json().get("details", {}).get("quantization_level", "unknown")
            )

    chip = platform.processor() or platform.machine()
    ram_gb = 0.0
    if sys.platform == "darwin":
        with contextlib.suppress(Exception):
            c_out = subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"], text=True, timeout=2
            ).strip()
            if c_out:
                chip = c_out
        with contextlib.suppress(Exception):
            m_out = subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"], text=True, timeout=2
            ).strip()
            ram_gb = round(int(m_out) / (1024**3), 1)
    return git_commit, ollama_version, quantization, ram_gb, chip


def _warm_ollama(base_url: str, model_tag: str, keep_alive: str) -> None:
    with contextlib.suppress(Exception):
        httpx.post(
            f"{base_url.rstrip('/')}/api/chat",
            json={"model": model_tag, "messages": [], "keep_alive": keep_alive},
            timeout=30.0,
        )


def _fmt_eta(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    mins, rem = divmod(sec, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins:02d}m {rem:02d}s"
    return f"{mins}m {rem:02d}s"


def run_eval_suite(
    *,
    suite: Literal["golden", "synthetic"],
    variants: list[str],
    k: int = 3,
    seed: int = 42,
    run_id: str | None = None,
    resume_run_id: str | None = None,
    max_minutes: float | None = None,
    limit: int | None = None,
    client_override: LLMClient | None = None,
    api_base_url: str | None = None,
    api_key: str | None = None,
    api_model: str | None = None,
    results_root: Path = RESULTS_ROOT,
    traces_root: Path = TRACES_ROOT,
) -> Path:
    """Run an evaluation suite sequentially with incremental persistence, resume, and ETA."""
    scenarios = load_scenarios(suite, limit=limit)
    cfg = load_llm_config()

    active_run_id = (
        resume_run_id or run_id or f"{suite}_{datetime.now(IST).strftime('%Y%m%d_%H%M%S')}"
    )
    run_dir = results_root / active_run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    raw_path = run_dir / "raw.jsonl"
    config_path = run_dir / "config.json"
    summary_path = run_dir / "summary.json"
    results_md_path = run_dir / "results.md"
    failures_md_path = run_dir / "failures.md"
    run_traces_dir = traces_root / active_run_id

    existing_records: list[ScenarioRunRecord] = []
    done_keys: set[tuple[str, int, str]] = set()
    if resume_run_id and raw_path.exists():
        for line in raw_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped:
                rec = ScenarioRunRecord.model_validate_json(stripped)
                existing_records.append(rec)
                done_keys.add((rec.variant, rec.run_idx, rec.scenario_id))

    model_tag = api_model or cfg.model
    if config_path.exists() and resume_run_id:
        run_config = EvalRunConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
        merged_variants = list(dict.fromkeys([*run_config.variants, *variants]))
        if merged_variants != run_config.variants:
            run_config = run_config.model_copy(update={"variants": merged_variants})
            config_path.write_text(
                json.dumps(run_config.model_dump(mode="json"), indent=2) + "\n",
                encoding="utf-8",
            )
    else:
        git_commit, ollama_ver, quant, ram_gb, chip = _collect_machine_and_ollama_info(
            cfg.base_url, model_tag
        )
        run_config = EvalRunConfig(
            run_id=active_run_id,
            suite=suite,
            variants=list(variants),
            k=k,
            seed=seed,
            model_tag=model_tag,
            quantization=quant if not api_base_url else "remote_api",
            num_ctx=cfg.num_ctx,
            think=any(VARIANT_SPECS[v].think for v in variants if v in VARIANT_SPECS),
            tool_mode=cfg.tool_mode,
            prompt_versions=_prompt_version_hashes(),
            git_commit=git_commit,
            ollama_version=ollama_ver,
            machine_chip=chip,
            ram_gb=ram_gb,
            started_at=datetime.now(IST).isoformat(),
        )
        config_path.write_text(
            json.dumps(run_config.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )

    # Build ordered work queue
    work_items: list[tuple[VariantSpec, int, EvalScenario]] = []
    for vname in variants:
        if vname not in VARIANT_SPECS:
            raise ValueError(f"Unknown variant: {vname!r}")
        spec = VARIANT_SPECS[vname]
        v_runs = 1 if spec.deterministic else k
        for r_idx in range(1, v_runs + 1):
            for sc in scenarios:
                if (spec.name, r_idx, sc.id) not in done_keys:
                    work_items.append((spec, r_idx, sc))

    needs_llm = any(spec.kind in ("llm", "solver") for spec, _, _ in work_items)
    client: LLMClient | None = client_override
    owned_ollama: OllamaClient | None = None
    if needs_llm and client is None:
        if api_base_url:
            client = OpenAICompatClient(
                config=cfg, api_key=api_key, base_url=api_base_url, model_override=api_model
            )
        else:
            _warm_ollama(cfg.base_url, model_tag, cfg.keep_alive)
            owned_ollama = OllamaClient(config=cfg, model_override=model_tag)
            client = owned_ollama

    # Time guard (EVAL_MAX_MINUTES env var or --max-minutes)
    env_max = os.environ.get("EVAL_MAX_MINUTES")
    effective_max_min = (
        max_minutes if max_minutes is not None else (float(env_max) if env_max else None)
    )
    deadline_monotonic = (
        (time_mod.monotonic() + effective_max_min * 60.0) if effective_max_min is not None else None
    )

    records = list(existing_records)
    completed_this_session = 0
    session_t0 = time_mod.monotonic()
    total_work = len(work_items)
    stopped_early = False

    try:
        with raw_path.open("a", encoding="utf-8") as raw_fp:
            for spec, r_idx, sc in work_items:
                if deadline_monotonic is not None and time_mod.monotonic() >= deadline_monotonic:
                    stopped_early = True
                    print(
                        f"[TIME GUARD] Reached EVAL_MAX_MINUTES ({effective_max_min}m); "
                        f"stopping cleanly. Resume with --resume {active_run_id}",
                        flush=True,
                    )
                    break

                rec = evaluate_scenario(
                    sc,
                    spec,
                    active_run_id,
                    r_idx,
                    client if spec.kind in ("llm", "solver") else None,
                    suite=suite,
                    traces_dir=run_traces_dir,
                )
                raw_fp.write(rec.model_dump_json() + "\n")
                raw_fp.flush()
                records.append(rec)
                completed_this_session += 1

                elapsed = time_mod.monotonic() - session_t0
                avg_sec = elapsed / max(1, completed_this_session)
                eta_sec = avg_sec * (total_work - completed_this_session)
                status_tag = "PASS" if rec.passed else "FAIL"
                print(
                    f"[{completed_this_session}/{total_work}] {spec.name} r{r_idx} {sc.id} "
                    f"| {status_tag} | {rec.latency_ms:.0f}ms | ETA {_fmt_eta(eta_sec)}",
                    flush=True,
                )
    finally:
        if owned_ollama is not None:
            owned_ollama.close()

    if not stopped_early:
        run_config = run_config.model_copy(update={"completed_at": datetime.now(IST).isoformat()})
        config_path.write_text(
            json.dumps(run_config.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )

    checker_path = run_dir / "checker_agreement.json"
    checker_data = (
        json.loads(checker_path.read_text(encoding="utf-8")) if checker_path.exists() else None
    )
    summary = summarize_records(records, run_config.variants, checker_agreement=checker_data)
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    results_md_path.write_text(render_results_markdown(run_config, summary), encoding="utf-8")
    failures_md_path.write_text(render_failures_markdown(records), encoding="utf-8")

    print(f"\nSaved eval artifacts to {run_dir}", flush=True)
    return run_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="HomeOps Agent Evaluation Harness.")
    parser.add_argument("--suite", choices=["golden", "synthetic"], default="golden")
    parser.add_argument(
        "--variants",
        type=str,
        default="",
        help="Comma-separated variants (default: suite defaults).",
    )
    parser.add_argument("--k", type=int, default=3, help="Runs per LLM variant (default 3).")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--run-id", type=str, default=None)
    parser.add_argument("--resume", type=str, default=None, help="Resume an existing run_id.")
    parser.add_argument("--max-minutes", type=float, default=None)
    parser.add_argument("--limit", type=int, default=None, help="Limit number of scenarios.")
    parser.add_argument("--api-base-url", type=str, default=None)
    parser.add_argument("--api-key", type=str, default=None)
    parser.add_argument("--api-model", type=str, default=None)
    args = parser.parse_args()

    default_vars = (
        list(DEFAULT_GOLDEN_VARIANTS)
        if args.suite == "golden"
        else list(DEFAULT_SYNTHETIC_VARIANTS)
    )
    variants = (
        [x.strip() for x in args.variants.split(",") if x.strip()]
        if args.variants
        else default_vars
    )

    run_eval_suite(
        suite=args.suite,
        variants=variants,
        k=args.k,
        seed=args.seed,
        run_id=args.run_id,
        resume_run_id=args.resume,
        max_minutes=args.max_minutes,
        limit=args.limit,
        api_base_url=args.api_base_url,
        api_key=args.api_key,
        api_model=args.api_model,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
