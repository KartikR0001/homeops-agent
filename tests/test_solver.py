"""Offline unit and stress tests for the OR-Tools CP-SAT solver and llm_solver variant."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

from evals.harness import VARIANT_SPECS, evaluate_scenario, load_scenarios
from evals.schema import EvalScenario
from homeops.agent.disruption import affected_bookings, reschedule
from homeops.agent.pipeline import run_agent
from homeops.baseline.parser import parse_request
from homeops.catalog import load_catalog
from homeops.constraints import (
    Schedule,
    ScheduledBooking,
    WorldState,
    churn,
    continuity_rate,
    validate_schedule,
)
from homeops.db import create_db_engine, create_session_factory, init_db
from homeops.llm.client import FakeLLMClient
from homeops.models import (
    AgentOutcome,
    Area,
    AssignmentHistory,
    Booking,
    BookingStatus,
    Disruption,
    DisruptionKind,
    Helper,
    Household,
    Skill,
    Task,
    TaskType,
    WorkingHours,
)
from homeops.seed import seed_world
from homeops.solver.cpsat import assign_with_solver
from homeops.time_rules import IST, expand_intent

WEEK_START = date(2026, 12, 14)


def _seeded_world_and_schedule(seed: int = 42) -> tuple[WorldState, Schedule]:
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    sf = create_session_factory(engine)
    with sf() as session:
        seeded = seed_world(session, week_start=WEEK_START, seed=seed)
    world = WorldState(
        helpers=seeded.helpers,
        households=seeded.households,
        history=seeded.history,
    )
    schedule = Schedule.from_bookings_and_tasks(seeded.bookings, seeded.tasks)
    return world, schedule


def _wh_all_days(start: time = time(8, 0), end: time = time(20, 0)) -> dict[int, WorkingHours]:
    return {d: WorkingHours(start=start, end=end) for d in range(7)}


def test_solver_main_example_on_seeded_world_passes_validate_schedule() -> None:
    world, existing = _seeded_world_and_schedule(seed=42)
    catalog = load_catalog()
    parsed = parse_request(
        "Deep clean the kitchen Saturday morning, laundry Tuesdays and Fridays, "
        "cook dinner for 4 on weekdays"
    )
    assert parsed.outcome == AgentOutcome.ASSIGN
    tasks: list[Task] = []
    for idx, intent in enumerate(parsed.intents, start=1):
        tasks.extend(
            expand_intent(
                intent,
                WEEK_START,
                catalog,
                household_id="HH1",
                source_request_id="REQ_SOLVER_MAIN",
                task_id_prefix=f"TS_{idx}",
            )
        )

    res1 = assign_with_solver(tasks, world, existing, time_limit_s=5.0)
    res2 = assign_with_solver(tasks, world, existing, time_limit_s=5.0)

    assert res1.outcome == AgentOutcome.ASSIGN
    assert len(res1.bookings) == len(tasks) == 8
    assert res1.unassigned_task_ids == []
    assert res1.violations == []
    assert res1.solver_status in ("OPTIMAL", "FEASIBLE")
    # Deterministic across repeated calls
    assert [(b.task_id, b.helper_id, b.start, b.end) for b in res1.bookings] == [
        (b.task_id, b.helper_id, b.start, b.end) for b in res2.bookings
    ]

    combined = Schedule(
        entries=[
            *existing.entries,
            *Schedule.from_bookings_and_tasks(res1.bookings, tasks).entries,
        ]
    )
    assert validate_schedule(world, combined) == []


def test_solver_passes_validate_schedule_on_50_synthetic_scenarios() -> None:
    all_synthetic: list[EvalScenario] = load_scenarios("synthetic")
    scenarios = [sc for sc in all_synthetic if sc.expected.tasks][:50]
    assert len(scenarios) == 50
    catalog = load_catalog()
    day_offsets = {
        "monday": 0,
        "tuesday": 1,
        "wednesday": 2,
        "thursday": 3,
        "friday": 4,
        "saturday": 5,
        "sunday": 6,
    }

    checked = 0
    for sc in scenarios:
        seed_num = 42
        if isinstance(sc.world, str) and sc.world.startswith("seed:"):
            seed_num = int(sc.world.split(":", 1)[1])
        world, existing = _seeded_world_and_schedule(seed=seed_num)

        req_step = next((s for s in sc.steps if s.type == "request"), None)
        hh_id = (
            req_step.household_id
            if req_step is not None and req_step.household_id
            else world.households[0].id
        )
        tasks: list[Task] = []
        for idx, exp in enumerate(sc.expected.tasks, start=1):
            day_date = sc.week_start + timedelta(days=day_offsets[exp.day])
            w_start_s, w_end_s = exp.window.split("-")
            sh, sm = (int(x) for x in w_start_s.split(":"))
            eh, em = (int(x) for x in w_end_s.split(":"))
            resolved = catalog.resolve(
                exp.type, details=exp.details or "", people_count=exp.people_count
            )
            tasks.append(
                Task(
                    id=f"TS_{sc.id}_{idx}",
                    household_id=hh_id,
                    type=exp.type,
                    details=exp.details or "",
                    duration_min=exp.duration_min,
                    required_skills=set(resolved.required_skills),
                    window_start=datetime.combine(day_date, time(sh, sm), tzinfo=IST),
                    window_end=datetime.combine(day_date, time(eh, em), tzinfo=IST),
                    people_count=exp.people_count,
                    source_request_id=f"SYN_{sc.id}",
                )
            )

        res = assign_with_solver(tasks, world, existing, time_limit_s=5.0)
        combined = Schedule(
            entries=[
                *existing.entries,
                *Schedule.from_bookings_and_tasks(res.bookings, tasks).entries,
            ]
        )
        assert validate_schedule(world, combined) == []
        checked += 1

    assert checked == 50


def test_solver_handles_deliberately_infeasible_cases_without_crashing() -> None:
    world = WorldState(
        helpers=[
            Helper(
                id="H1",
                name="Single Cleaner",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT},
                working_hours=_wh_all_days(time(9, 0), time(12, 0)),
                daily_cap_minutes=120,
            )
        ],
        households=[
            Household(
                id="HH1",
                name="HSR Home",
                area=Area.HSR_LAYOUT,
                address_label="HSR Sector 2",
            ),
            Household(
                id="HH2",
                name="Koramangala Home",
                area=Area.KORAMANGALA,
                address_label="Koramangala 4th Block",
            ),
        ],
        history=[],
    )

    # 1. Impossible skill (cooking requested, only cleaner exists)
    t_no_skill = Task(
        id="T_COOK",
        household_id="HH1",
        type=TaskType.COOKING,
        details="dinner",
        duration_min=60,
        required_skills={Skill.COOKING},
        window_start=datetime(2026, 12, 14, 9, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 14, 12, 0, tzinfo=IST),
        source_request_id="REQ_INF_1",
    )
    res_skill = assign_with_solver([t_no_skill], world, Schedule())
    assert res_skill.outcome == AgentOutcome.REFUSE
    assert res_skill.bookings == []
    assert res_skill.unassigned_task_ids == ["T_COOK"]
    assert res_skill.refusal_reason is not None
    assert "NO_VALID_ASSIGNMENT" in res_skill.refusal_reason

    # 2. Unserved area
    t_no_area = Task(
        id="T_AREA",
        household_id="HH2",
        type=TaskType.CLEANING,
        details="",
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 14, 9, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 14, 12, 0, tzinfo=IST),
        source_request_id="REQ_INF_2",
    )
    res_area = assign_with_solver([t_no_area], world, Schedule())
    assert res_area.outcome == AgentOutcome.REFUSE
    assert res_area.bookings == []
    assert res_area.unassigned_task_ids == ["T_AREA"]

    # 3. Partial feasibility: 2 identical 120-min tasks in 09:00-12:00 with cap=120
    # -> 1 assigned, 1 unassigned.
    t1 = Task(
        id="T_CAP_1",
        household_id="HH1",
        type=TaskType.CLEANING,
        duration_min=120,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 14, 9, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 14, 12, 0, tzinfo=IST),
        source_request_id="REQ_INF_3",
    )
    t2 = t1.model_copy(update={"id": "T_CAP_2"})
    res_cap = assign_with_solver([t1, t2], world, Schedule())
    assert res_cap.outcome == AgentOutcome.REFUSE
    assert len(res_cap.bookings) == 1
    assert len(res_cap.unassigned_task_ids) == 1
    assert (
        validate_schedule(world, Schedule.from_bookings_and_tasks(res_cap.bookings, [t1, t2])) == []
    )


def test_solver_respects_travel_buffers_and_lexicographic_objective() -> None:
    world = WorldState(
        helpers=[
            Helper(
                id="H1",
                name="Returning Heavy",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT, Area.KORAMANGALA},
                working_hours=_wh_all_days(time(8, 0), time(18, 0)),
                daily_cap_minutes=360,
            ),
            Helper(
                id="H2",
                name="New Light",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT, Area.KORAMANGALA},
                working_hours=_wh_all_days(time(8, 0), time(18, 0)),
                daily_cap_minutes=360,
            ),
        ],
        households=[
            Household(id="HH1", name="HSR 1", area=Area.HSR_LAYOUT, address_label="HSR"),
            Household(id="HH2", name="Kora 1", area=Area.KORAMANGALA, address_label="Kora"),
        ],
        history=[AssignmentHistory(household_id="HH1", helper_id="H1", times_served=3)],
    )

    # Continuity beats fairness: H1 has served HH1 before, so even with an existing booking
    # on another day, H1 is preferred for HH1's new task.
    existing_t = Task(
        id="T_EX",
        household_id="HH2",
        type=TaskType.CLEANING,
        duration_min=120,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 15, 8, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 15, 12, 0, tzinfo=IST),
        source_request_id="REQ_EX",
    )
    existing_b = Booking(
        id="B_EX",
        task_id="T_EX",
        helper_id="H1",
        start=datetime(2026, 12, 15, 8, 0, tzinfo=IST),
        end=datetime(2026, 12, 15, 10, 0, tzinfo=IST),
        status=BookingStatus.PLANNED,
    )
    existing = Schedule(entries=[ScheduledBooking(booking=existing_b, task=existing_t)])

    # Different-area travel buffer check on Tuesday: H1 finishes at HH2 (Koramangala) at 10:00.
    # For HH1 (HSR Layout), 45-min buffer means earliest valid slot on H1 is 11:00
    # (on 30-min grid: 10:00 and 10:30 violate buffer; 11:00 is valid).
    t_hh1 = Task(
        id="T_HH1",
        household_id="HH1",
        type=TaskType.CLEANING,
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 15, 10, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 15, 13, 0, tzinfo=IST),
        source_request_id="REQ_CONT",
    )
    res_cont = assign_with_solver([t_hh1], world, existing)
    assert res_cont.outcome == AgentOutcome.ASSIGN
    assert res_cont.bookings[0].helper_id == "H1"
    assert res_cont.bookings[0].start == datetime(2026, 12, 15, 11, 0, tzinfo=IST)

    # Fairness beats earlier start: H1 already has 120m from existing_b, so H2 (0m)
    # gets BOTH 60m tasks for HH2 (keeping max_load at 120m instead of 180m).
    t_f1 = Task(
        id="T_F1",
        household_id="HH2",
        type=TaskType.CLEANING,
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 16, 9, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 16, 12, 0, tzinfo=IST),
        source_request_id="REQ_FAIR",
    )
    t_f2 = Task(
        id="T_F2",
        household_id="HH2",
        type=TaskType.CLEANING,
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 16, 10, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 16, 13, 0, tzinfo=IST),
        source_request_id="REQ_FAIR",
    )
    res_fair = assign_with_solver([t_f1, t_f2], world, existing)
    assert res_fair.outcome == AgentOutcome.ASSIGN
    assert all(b.helper_id == "H2" for b in res_fair.bookings)
    # Same home (HH2) allows 0-min back-to-back: 09:00-10:00 and 10:00-11:00!
    starts = sorted(b.start for b in res_fair.bookings)
    assert starts == [
        datetime(2026, 12, 16, 9, 0, tzinfo=IST),
        datetime(2026, 12, 16, 10, 0, tzinfo=IST),
    ]


def test_llm_solver_pipeline_and_eval_harness_with_fake_llm(tmp_path: Path) -> None:
    world, existing = _seeded_world_and_schedule(seed=42)
    fake_client = FakeLLMClient(
        [
            # 1) understand_request structured response
            {
                "action": "submit_intents",
                "intents": [
                    {
                        "type": "laundry",
                        "details": "",
                        "days": ["tuesday"],
                        "time_word": "morning",
                    }
                ],
            },
            # 2) outbox draft (will be fact-checked; falls back to template if mismatched)
            {"text": "HomeOps update for HH1: Tue 08:00-09:00 laundry scheduled."},
        ]
    )

    res = run_agent(
        "Laundry on Tuesday morning",
        world,
        WEEK_START,
        fake_client,
        use_validator=True,
        assigner="solver",
        household_id="HH1",
        existing_schedule=existing,
        traces_dir=tmp_path / "traces",
        trace_id="trace_solver_unit",
    )
    assert res.outcome == AgentOutcome.ASSIGN
    assert len(res.bookings) == 1
    assert len(res.messages) == 1
    assert (tmp_path / "traces" / "trace_solver_unit.json").exists()
    combined = Schedule(
        entries=[
            *existing.entries,
            *Schedule.from_bookings_and_tasks(res.bookings, res.tasks).entries,
        ]
    )
    assert validate_schedule(world, combined) == []

    # Also confirm evals/harness.py runs llm_solver cleanly on G01 with FakeLLMClient
    g01 = load_scenarios("golden", limit=1)[0]
    fake_eval_client = FakeLLMClient(
        [
            {
                "action": "submit_intents",
                "intents": [
                    {
                        "type": "deep_cleaning",
                        "details": "kitchen",
                        "days": ["saturday"],
                        "time_word": "morning",
                    }
                ],
            },
            {"text": "Saturday morning deep cleaning scheduled."},
        ]
    )
    rec = evaluate_scenario(
        g01,
        VARIANT_SPECS["llm_solver"],
        "test_run",
        1,
        fake_eval_client,
        suite="golden",
        traces_dir=tmp_path / "eval_traces",
    )
    assert rec.variant == "llm_solver"
    assert rec.schedule_valid is True
    assert rec.double_booking is False


def test_solver_disruption_comparison_beats_greedy_order_on_contention() -> None:
    """Compare CP-SAT disruption rescheduler vs Phase 5 ordered strategy under contention.

    Scenario: Sick helper H_SICK had two Monday morning bookings (B1 at 09:00 for HH1,
    B2 at 10:00 for HH2).
    - H_BOTH has served BOTH HH1 and HH2, and has daily cap 120m (free 09:00-12:00).
    - H_ONLY_HH1 has served HH1 ONLY and is only free 09:00-10:00 (working_hours 09:00-10:00).
    - H_UNAFFECTED has an unrelated booking B_FROZEN that must never move (churn == 0).

    Sequential greedy (Phase 5) picks H_BOTH or H_ONLY_HH1 for B1 depending on tie-break;
    when H_BOTH has higher times_served for HH1, greedy gives B1 to H_BOTH (09:00-10:00)
    and then H_BOTH has a 30-min travel buffer to HH2 so B2 (10:00-11:00) cannot start at
    10:00 -> B2 is shifted off-slot or dropped if window is tight (10:00-11:00)!
    Global CP-SAT assigns B1 -> H_ONLY_HH1 (09:00-10:00) and B2 -> H_BOTH (10:00-11:00),
    keeping BOTH bookings assigned with 100% continuity, 0 time shift, and 0 churn!
    """
    world = WorldState(
        helpers=[
            Helper(
                id="H_SICK",
                name="Priya S",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT},
                working_hours=_wh_all_days(time(8, 0), time(18, 0)),
                daily_cap_minutes=300,
            ),
            Helper(
                id="H_BOTH",
                name="Sunita Verma",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT},
                working_hours=_wh_all_days(time(9, 0), time(12, 0)),
                daily_cap_minutes=120,
            ),
            Helper(
                id="H_ONLY_HH1",
                name="Meena Kumari",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT},
                working_hours=_wh_all_days(time(9, 0), time(10, 0)),
                daily_cap_minutes=60,
            ),
            Helper(
                id="H_FROZEN",
                name="Deepa Hegde",
                skills={Skill.CLEANING},
                areas={Area.HSR_LAYOUT},
                working_hours=_wh_all_days(time(8, 0), time(18, 0)),
                daily_cap_minutes=300,
            ),
        ],
        households=[
            Household(id="HH1", name="Home 1", area=Area.HSR_LAYOUT, address_label="HSR 1"),
            Household(id="HH2", name="Home 2", area=Area.HSR_LAYOUT, address_label="HSR 2"),
            Household(id="HH3", name="Home 3", area=Area.HSR_LAYOUT, address_label="HSR 3"),
        ],
        history=[
            AssignmentHistory(household_id="HH1", helper_id="H_BOTH", times_served=5),
            AssignmentHistory(household_id="HH1", helper_id="H_ONLY_HH1", times_served=1),
            AssignmentHistory(household_id="HH2", helper_id="H_BOTH", times_served=3),
            AssignmentHistory(household_id="HH3", helper_id="H_FROZEN", times_served=4),
        ],
    )

    t1 = Task(
        id="T1",
        household_id="HH1",
        type=TaskType.CLEANING,
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 14, 9, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 14, 10, 0, tzinfo=IST),
        source_request_id="REQ_D",
    )
    t2 = Task(
        id="T2",
        household_id="HH2",
        type=TaskType.CLEANING,
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 14, 10, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 14, 11, 0, tzinfo=IST),
        source_request_id="REQ_D",
    )
    t3 = Task(
        id="T3",
        household_id="HH3",
        type=TaskType.CLEANING,
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=datetime(2026, 12, 14, 14, 0, tzinfo=IST),
        window_end=datetime(2026, 12, 14, 16, 0, tzinfo=IST),
        source_request_id="REQ_D",
    )
    b1 = Booking(
        id="B1",
        task_id="T1",
        helper_id="H_SICK",
        start=datetime(2026, 12, 14, 9, 0, tzinfo=IST),
        end=datetime(2026, 12, 14, 10, 0, tzinfo=IST),
    )
    b2 = Booking(
        id="B2",
        task_id="T2",
        helper_id="H_SICK",
        start=datetime(2026, 12, 14, 10, 0, tzinfo=IST),
        end=datetime(2026, 12, 14, 11, 0, tzinfo=IST),
    )
    b3 = Booking(
        id="B3_FROZEN",
        task_id="T3",
        helper_id="H_FROZEN",
        start=datetime(2026, 12, 14, 14, 0, tzinfo=IST),
        end=datetime(2026, 12, 14, 15, 0, tzinfo=IST),
    )
    before = Schedule.from_bookings_and_tasks([b1, b2, b3], [t1, t2, t3])
    disruption = Disruption(
        id="DIS_CONT",
        kind=DisruptionKind.HELPER_UNAVAILABLE,
        helper_id="H_SICK",
        start=datetime(2026, 12, 14, 0, 0, tzinfo=IST),
        end=datetime(2026, 12, 14, 23, 59, tzinfo=IST),
        raw_text="Priya S called in sick today",
    )
    aff = affected_bookings(disruption, before)
    assert aff == {"B1", "B2"}

    # Phase 5 ordered strategy
    res_greedy = reschedule(
        disruption,
        world,
        before,
        FakeLLMClient([{"text": "Update 1"}, {"text": "Update 2"}]),
        use_solver=False,
    )
    after_greedy = Schedule.from_bookings_and_tasks(res_greedy.bookings, res_greedy.tasks)
    assert validate_schedule(world, after_greedy) == []
    assert churn(before, after_greedy, aff) == 0

    # Phase 8 CP-SAT disruption solver (unaffected B3_FROZEN fixed as constant)
    res_solver = reschedule(
        disruption,
        world,
        before,
        FakeLLMClient([{"text": "Update 1"}, {"text": "Update 2"}]),
        use_solver=True,
    )
    after_solver = Schedule.from_bookings_and_tasks(res_solver.bookings, res_solver.tasks)
    assert validate_schedule(world, after_solver) == []
    assert churn(before, after_solver, aff) == 0

    greedy_cont = continuity_rate(world, after_greedy)
    solver_cont = continuity_rate(world, after_solver)
    # Greedy assigns H_BOTH to B1 (higher history), forcing B2 onto H_FROZEN (new helper for HH2
    # -> continuity drops to 2/3 and triggers a NEW_HELPER_FOR_HOUSEHOLD pending approval).
    # Global CP-SAT assigns H_ONLY_HH1 -> B1 and H_BOTH -> B2:
    # 100% continuity, 0 approvals, and 0 churn.
    assert len(after_solver.active_entries()) == 3
    assert solver_cont == 1.0
    assert greedy_cont < solver_cont
    assert len(res_solver.approvals) == 0
    assert len(res_greedy.approvals) == 1
    assert any(b.id == "B3_FROZEN" and b.helper_id == "H_FROZEN" for b in res_solver.bookings)
    # Confirm B1 and B2 kept their exact original start times without dropping either!
    b_map = {b.id: b for b in res_solver.bookings}
    assert b_map["B1"].helper_id == "H_ONLY_HH1"
    assert b_map["B2"].helper_id == "H_BOTH"
    assert b_map["B1"].start == b1.start
    assert b_map["B2"].start == b2.start
    assert timedelta(minutes=0) == b_map["B1"].start - b1.start
