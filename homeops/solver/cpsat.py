"""OR-Tools CP-SAT assigner mirroring homeops/constraints.py.

Decision variables:
- For each task, choose at most one (helper, start slot) from 30-minute slots inside
  the task's time window, or leave the task unassigned.

Hard constraints (mirroring homeops/constraints.py):
- Skills match, household area served, booking inside task window, booking inside
  helper's IST working hours (no cross-midnight), exact task duration, no overlaps,
  travel buffer between different homes (30 min same area / 45 min different area,
  0 min same home), and daily hours cap per IST day.

Lexicographic objective priority:
1. Maximise assigned tasks.
2. Maximise continuity (helpers who have served the household before).
3. Minimise maximum helper weekly load (fairness).
4. Prefer earlier start slots within each task window.

Post-solve invariant:
- ALWAYS runs homeops.constraints.validate_schedule() on the result. Any disagreement
  between the CP-SAT model and constraints.py raises SolverConstraintDisagreementError.
"""

from __future__ import annotations

import time as time_mod
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from ortools.sat.python import cp_model
from pydantic import BaseModel, Field

from homeops.constraints import (
    ACTIVE_BOOKING_STATUSES,
    DIFF_AREA_TRAVEL_BUFFER_MIN,
    SAME_AREA_TRAVEL_BUFFER_MIN,
    Schedule,
    ScheduledBooking,
    Violation,
    WorldState,
    check_daily_cap,
    check_overlaps,
    validate_schedule,
)
from homeops.models import AgentOutcome, Booking, BookingStatus, Task
from homeops.time_rules import IST

SLOT_STEP = timedelta(minutes=30)
DEFAULT_SOLVER_SEED = 42


class SolverConstraintDisagreementError(RuntimeError):
    """Raised when a CP-SAT solution violates homeops.constraints.validate_schedule()."""

    def __init__(self, violations: list[Violation]) -> None:
        self.violations = violations
        summary = "; ".join(f"{v.code.value}: {v.message}" for v in violations)
        super().__init__(f"CP-SAT solver disagreed with constraints.validate_schedule(): {summary}")


class SolverResult(BaseModel):
    """Structured output of assign_with_solver()."""

    outcome: AgentOutcome
    bookings: list[Booking] = Field(default_factory=list)
    unassigned_task_ids: list[str] = Field(default_factory=list)
    refusal_reason: str | None = None
    solver_status: str = "OPTIMAL"
    solve_time_ms: float = Field(default=0.0, ge=0.0)
    objective_value: float | None = None
    violations: list[Violation] = Field(default_factory=list)


@dataclass(frozen=True)
class _Candidate:
    var_id: int
    task_idx: int
    task: Task
    helper_id: str
    household_id: str
    start: datetime
    end: datetime
    day: date
    duration_min: int
    duration_sec: int
    is_continuity: bool
    is_preferred_slot: bool
    early_steps: int
    var: Any  # cp_model.IntVar


def _split_seconds_by_ist_day(start: datetime, end: datetime) -> list[tuple[date, int]]:
    """Split [start, end) into whole seconds per IST calendar day."""
    cur = start.astimezone(IST)
    end_ist = end.astimezone(IST)
    parts: list[tuple[date, int]] = []
    while cur < end_ist:
        next_midnight = datetime.combine(
            cur.date() + timedelta(days=1),
            datetime.min.time(),
            tzinfo=IST,
        )
        seg_end = min(end_ist, next_midnight)
        sec = int(round((seg_end - cur).total_seconds()))
        parts.append((cur.date(), sec))
        cur = seg_end
    return parts


def _normalize_existing_entries(
    existing_bookings: Schedule | Sequence[ScheduledBooking] | Sequence[Booking] | None,
    existing_tasks: Sequence[Task] | None = None,
) -> tuple[list[ScheduledBooking], bool]:
    """Return (entries, has_task_context) for any supported existing_bookings input."""
    if existing_bookings is None:
        return [], True
    if isinstance(existing_bookings, Schedule):
        return list(existing_bookings.entries), True
    items = list(existing_bookings)
    if not items:
        return [], True
    if isinstance(items[0], ScheduledBooking):
        return [item for item in items if isinstance(item, ScheduledBooking)], True

    # Bare list[Booking]
    task_by_id = {t.id: t for t in (existing_tasks or [])}
    entries = [
        ScheduledBooking(booking=b, task=task_by_id.get(b.task_id))
        for b in items
        if isinstance(b, Booking)
    ]
    has_all_tasks = all(
        e.resolved_task() is not None
        for e in entries
        if e.booking.status in ACTIVE_BOOKING_STATUSES
    )
    return entries, has_all_tasks


def _intervals_conflict(
    start_a: datetime,
    end_a: datetime,
    hh_a: str | None,
    start_b: datetime,
    end_b: datetime,
    hh_b: str | None,
    household_areas: dict[str, str],
) -> bool:
    """Return True if two bookings for the same helper overlap or violate travel buffer."""
    if start_a < end_b and start_b < end_a:
        return True
    if hh_a is None or hh_b is None or hh_a == hh_b:
        return False
    area_a = household_areas.get(hh_a)
    area_b = household_areas.get(hh_b)
    same_area = area_a is not None and area_b is not None and area_a == area_b
    req_buf = timedelta(
        minutes=SAME_AREA_TRAVEL_BUFFER_MIN if same_area else DIFF_AREA_TRAVEL_BUFFER_MIN
    )
    if end_a <= start_b:
        return (start_b - end_a) < req_buf
    return (start_a - end_b) < req_buf


def assign_with_solver(
    tasks: Sequence[Task],
    world: WorldState,
    existing_bookings: Schedule | Sequence[ScheduledBooking] | Sequence[Booking] | None = None,
    time_limit_s: float = 5.0,
    *,
    existing_tasks: Sequence[Task] | None = None,
    booking_id_prefix: str = "B_SOLVER",
    booking_id_overrides: dict[str, str] | None = None,
    disallowed_helper_intervals: dict[str, list[tuple[datetime, datetime]]] | None = None,
    preferred_slots: dict[str, datetime] | None = None,
) -> SolverResult:
    """Assign tasks using OR-Tools CP-SAT and verify with constraints.validate_schedule().

    Never hides solver/validator disagreement: raises SolverConstraintDisagreementError
    if validate_schedule() reports any violation on the solver output.
    """
    t0 = time_mod.perf_counter()
    task_list = list(tasks)
    existing_entries, existing_has_tasks = _normalize_existing_entries(
        existing_bookings, existing_tasks
    )
    active_existing = [e for e in existing_entries if e.booking.status in ACTIVE_BOOKING_STATUSES]

    if not task_list:
        return SolverResult(
            outcome=AgentOutcome.ASSIGN,
            bookings=[],
            unassigned_task_ids=[],
            solver_status="TRIVIAL",
            solve_time_ms=round((time_mod.perf_counter() - t0) * 1000.0, 2),
        )

    helper_map = world.helper_map()
    household_map = world.household_map()
    household_areas: dict[str, str] = {hh_id: hh.area.value for hh_id, hh in household_map.items()}
    history_map = world.history_map()
    disallowed = disallowed_helper_intervals or {}
    pref_slots = preferred_slots or {}
    id_overrides = booking_id_overrides or {}

    # Index active existing bookings by helper for compatibility checks, daily caps, and load.
    existing_by_helper: dict[str, list[tuple[datetime, datetime, str | None]]] = defaultdict(list)
    existing_daily_sec: dict[tuple[str, date], int] = defaultdict(int)
    existing_weekly_min: dict[str, int] = defaultdict(int)

    for entry in active_existing:
        b = entry.booking
        t_ex = entry.resolved_task()
        hh_ex = t_ex.household_id if t_ex is not None else None
        s_ist = b.start.astimezone(IST)
        e_ist = b.end.astimezone(IST)
        existing_by_helper[b.helper_id].append((s_ist, e_ist, hh_ex))
        for day_ist, sec in _split_seconds_by_ist_day(s_ist, e_ist):
            existing_daily_sec[(b.helper_id, day_ist)] += sec
        existing_weekly_min[b.helper_id] += int(round((e_ist - s_ist).total_seconds() / 60.0))

    model = cp_model.CpModel()
    candidates_by_task: list[list[_Candidate]] = [[] for _ in task_list]
    candidates_by_helper: dict[str, list[_Candidate]] = defaultdict(list)
    candidates_by_helper_day: dict[tuple[str, date], list[_Candidate]] = defaultdict(list)

    sorted_helpers = sorted(world.helpers, key=lambda h: h.id)
    next_var_id = 0

    for t_idx, task in enumerate(task_list):
        hh = household_map.get(task.household_id)
        if hh is None:
            continue
        duration = timedelta(minutes=task.duration_min)
        win_start = task.window_start.astimezone(IST)
        win_end = task.window_end.astimezone(IST)
        if win_start + duration > win_end:
            continue

        # Enumerate 30-min grid start times inside [win_start, win_end - duration].
        slot_starts: list[datetime] = []
        cursor = win_start
        while cursor + duration <= win_end:
            slot_starts.append(cursor)
            cursor += SLOT_STEP

        pref_dt = pref_slots.get(task.id)
        pref_ist = pref_dt.astimezone(IST) if pref_dt is not None else None
        if (
            pref_ist is not None
            and win_start <= pref_ist
            and pref_ist + duration <= win_end
            and pref_ist not in slot_starts
        ):
            slot_starts.append(pref_ist)
            slot_starts.sort()

        dur_sec = task.duration_min * 60

        for helper in sorted_helpers:
            if not task.required_skills.issubset(helper.skills):
                continue
            if hh.area not in helper.areas:
                continue

            helper_existing = existing_by_helper.get(helper.id, [])
            helper_blocked = disallowed.get(helper.id, [])
            is_cont = history_map.get((task.household_id, helper.id), 0) > 0
            cap_sec = helper.daily_cap_minutes * 60

            for start_ist in slot_starts:
                end_ist = start_ist + duration
                # Working hours check (same IST calendar day, inside working_hours[weekday]).
                if start_ist.date() != end_ist.date():
                    continue
                wh = helper.working_hours.get(start_ist.weekday())
                if wh is None or start_ist.time() < wh.start or end_ist.time() > wh.end:
                    continue

                # Disallowed intervals (e.g. sick helper unavailability during disruption).
                if any(
                    start_ist < blk_end.astimezone(IST) and blk_start.astimezone(IST) < end_ist
                    for blk_start, blk_end in helper_blocked
                ):
                    continue

                # Daily cap check against existing active bookings on that IST day.
                day_ist = start_ist.date()
                if existing_daily_sec.get((helper.id, day_ist), 0) + dur_sec > cap_sec:
                    continue

                # Non-overlap & travel buffer check against existing active bookings.
                conflict_existing = False
                for ex_start, ex_end, ex_hh in helper_existing:
                    if _intervals_conflict(
                        start_ist,
                        end_ist,
                        task.household_id,
                        ex_start,
                        ex_end,
                        ex_hh,
                        household_areas,
                    ):
                        conflict_existing = True
                        break
                if conflict_existing:
                    continue

                early_steps = max(0, int((start_ist - win_start).total_seconds() // 60))
                var = model.new_bool_var(f"x_t{t_idx}_h{helper.id}_v{next_var_id}")
                cand = _Candidate(
                    var_id=next_var_id,
                    task_idx=t_idx,
                    task=task,
                    helper_id=helper.id,
                    household_id=task.household_id,
                    start=start_ist,
                    end=end_ist,
                    day=day_ist,
                    duration_min=task.duration_min,
                    duration_sec=dur_sec,
                    is_continuity=is_cont,
                    is_preferred_slot=(pref_ist is not None and start_ist == pref_ist),
                    early_steps=early_steps,
                    var=var,
                )
                next_var_id += 1
                candidates_by_task[t_idx].append(cand)
                candidates_by_helper[helper.id].append(cand)
                candidates_by_helper_day[(helper.id, day_ist)].append(cand)

    # Hard constraint 1: each task is assigned to at most one (helper, start slot).
    for cands in candidates_by_task:
        if cands:
            model.add(sum(c.var for c in cands) <= 1)

    # Hard constraint 2: pairwise non-overlap and travel buffer per helper across new tasks.
    max_buf_td = timedelta(minutes=DIFF_AREA_TRAVEL_BUFFER_MIN)
    for _helper_id, h_cands in candidates_by_helper.items():
        ordered = sorted(h_cands, key=lambda c: (c.start, c.end, c.task_idx, c.var_id))
        n = len(ordered)
        for i in range(n):
            ca = ordered[i]
            cutoff = ca.end + max_buf_td
            for j in range(i + 1, n):
                cb = ordered[j]
                if cb.start >= cutoff:
                    break
                if ca.task_idx == cb.task_idx:
                    continue
                if _intervals_conflict(
                    ca.start,
                    ca.end,
                    ca.household_id,
                    cb.start,
                    cb.end,
                    cb.household_id,
                    household_areas,
                ):
                    model.add(ca.var + cb.var <= 1)

    # Hard constraint 3: daily cap per (helper, IST day).
    for (helper_id, day_ist), day_cands in candidates_by_helper_day.items():
        helper = helper_map[helper_id]
        cap_sec = helper.daily_cap_minutes * 60
        used_sec = existing_daily_sec.get((helper_id, day_ist), 0)
        model.add(used_sec + sum(c.duration_sec * c.var for c in day_cands) <= cap_sec)

    # Fairness variable: maximum weekly booked minutes across helpers who have
    # at least one feasible candidate variable (so unchangeable loads on unrelated
    # helpers never mask fairness among the helpers actually being scheduled).
    active_helpers = [h for h in sorted_helpers if h.id in candidates_by_helper]
    total_new_min = sum(t.duration_min for t in task_list)
    max_existing_min = max((existing_weekly_min.get(h.id, 0) for h in active_helpers), default=0)
    max_load_ub = max_existing_min + total_new_min
    max_load = model.new_int_var(0, max_load_ub, "max_helper_load_min")

    for h in active_helpers:
        base_min = existing_weekly_min.get(h.id, 0)
        h_cands = candidates_by_helper.get(h.id, [])
        model.add(max_load >= base_min + sum(c.duration_min * c.var for c in h_cands))

    # Lexicographic integer objective weights (strict priority, guaranteed no int64 overflow):
    # Priority 1: maximise assigned tasks
    # Priority 2: maximise continuity
    # Priority 2b (disruptions only, when preferred_slots given): keep original start slot
    # Priority 3: minimise maximum helper load (fairness)
    # Priority 4: prefer earlier start slots inside window
    all_cands = [c for cands in candidates_by_task for c in cands]
    max_early_sum = sum(
        max((c.early_steps for c in cands), default=0) for cands in candidates_by_task
    )
    w_early = 1
    w_fair = max(max_early_sum + 1, 1)
    max_fair_penalty = (max_load_ub + 1) * w_fair

    n_tasks = len(task_list)
    if pref_slots:
        w_pref = max_fair_penalty + max_early_sum + 1
        w_cont = (n_tasks + 1) * w_pref
        w_assign = (
            (n_tasks + 1) * w_cont + (n_tasks + 1) * w_pref + max_fair_penalty + max_early_sum + 1
        )
    else:
        w_pref = 0
        w_cont = max_fair_penalty + max_early_sum + 1
        w_assign = (n_tasks + 1) * w_cont + max_fair_penalty + max_early_sum + 1

    objective_terms: list[Any] = [-w_fair * max_load]
    for c in all_cands:
        coeff = w_assign
        if c.is_continuity:
            coeff += w_cont
        if w_pref and c.is_preferred_slot:
            coeff += w_pref
        coeff -= w_early * c.early_steps
        objective_terms.append(coeff * c.var)

    model.maximize(sum(objective_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(time_limit_s)
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = DEFAULT_SOLVER_SEED

    status_code = solver.solve(model)
    status_name = str(solver.status_name(status_code))
    solve_ms = round((time_mod.perf_counter() - t0) * 1000.0, 2)

    bookings: list[Booking] = []
    new_entries: list[ScheduledBooking] = []
    assigned_task_ids: set[str] = set()

    if status_code in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for t_idx, cands in enumerate(candidates_by_task):
            chosen: _Candidate | None = None
            for c in cands:
                if solver.value(c.var) == 1:
                    chosen = c
                    break
            if chosen is not None:
                task = task_list[t_idx]
                bid = id_overrides.get(task.id, f"{booking_id_prefix}_{t_idx + 1}")
                booking = Booking(
                    id=bid,
                    task_id=task.id,
                    helper_id=chosen.helper_id,
                    start=chosen.start,
                    end=chosen.end,
                    status=BookingStatus.PLANNED,
                )
                bookings.append(booking)
                new_entries.append(ScheduledBooking(booking=booking, task=task))
                assigned_task_ids.add(task.id)

    # Mandatory post-solve verification against single-source-of-truth constraints.py!
    combined_schedule = Schedule(entries=[*existing_entries, *new_entries])
    if existing_has_tasks:
        violations = validate_schedule(world, combined_schedule)
    else:
        # Caller provided bare existing bookings without tasks: validate all new bookings
        # fully, plus overlap and daily-cap invariants across the combined schedule.
        violations = [
            *validate_schedule(world, Schedule(entries=new_entries)),
            *check_overlaps(world, combined_schedule),
            *check_daily_cap(world, combined_schedule),
        ]

    if violations:
        raise SolverConstraintDisagreementError(violations)

    unassigned_task_ids = [t.id for t in task_list if t.id not in assigned_task_ids]
    obj_val = (
        float(solver.objective_value)
        if status_code in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        else None
    )

    if unassigned_task_ids:
        return SolverResult(
            outcome=AgentOutcome.REFUSE,
            bookings=bookings,
            unassigned_task_ids=unassigned_task_ids,
            refusal_reason=(
                "NO_VALID_ASSIGNMENT: solver could not validly assign task(s) "
                + ", ".join(unassigned_task_ids)
            ),
            solver_status=status_name,
            solve_time_ms=solve_ms,
            objective_value=obj_val,
            violations=[],
        )

    return SolverResult(
        outcome=AgentOutcome.ASSIGN,
        bookings=bookings,
        unassigned_task_ids=[],
        refusal_reason=None,
        solver_status=status_name,
        solve_time_ms=solve_ms,
        objective_value=obj_val,
        violations=[],
    )
