"""End-to-end and component tests for the rules-only baseline dispatcher."""

from __future__ import annotations

from datetime import date, time

from homeops.baseline import assign_tasks, parse_request, run_baseline
from homeops.constraints import Schedule, WorldState, validate_schedule
from homeops.db import create_db_engine, create_session_factory, init_db
from homeops.models import AgentOutcome, Skill, TaskType
from homeops.seed import SeededWorld, seed_world
from homeops.time_rules import TimeWord

MONDAY = date(2026, 12, 14)
MAIN_REQUEST = (
    "Deep clean the kitchen Saturday morning, "
    "laundry Tuesdays and Fridays, "
    "cook dinner for 4 on weekdays"
)


def _seeded_world() -> tuple[WorldState, Schedule, SeededWorld]:
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        seeded = seed_world(session, week_start=MONDAY, seed=42)
    world = WorldState(
        helpers=seeded.helpers,
        households=seeded.households,
        history=seeded.history,
    )
    existing = Schedule.from_bookings_and_tasks(seeded.bookings, seeded.tasks)
    return world, existing, seeded


def test_baseline_handles_main_example_request_end_to_end_zero_violations() -> None:
    world, existing, seeded = _seeded_world()
    result = run_baseline(
        MAIN_REQUEST,
        world,
        MONDAY,
        household_id="HH1",
        existing_schedule=existing,
    )

    assert result.outcome == AgentOutcome.ASSIGN
    assert result.refusal_reason is None
    assert len(result.tasks) == 8  # 1 Sat deep clean + 2 Tue/Fri laundry + 5 Mon-Fri dinners
    assert len(result.bookings) == 8
    assert len(result.messages) == 1

    combined = Schedule.from_bookings_and_tasks(
        bookings=[*seeded.bookings, *result.bookings],
        tasks=[*seeded.tasks, *result.tasks],
    )
    assert validate_schedule(world, combined) == []


def test_baseline_refuses_skill_nobody_has() -> None:
    world, existing, _ = _seeded_world()

    # 1) Unrecognized skill outside catalog (plumbing) -> REFUSE UNPARSEABLE.
    res_unknown = run_baseline(
        "Fix the plumbing Saturday morning",
        world,
        MONDAY,
        household_id="HH1",
        existing_schedule=existing,
    )
    assert res_unknown.outcome == AgentOutcome.REFUSE
    assert res_unknown.refusal_reason is not None
    assert "UNPARSEABLE" in res_unknown.refusal_reason

    # 2) Valid catalog skill (ironing), but world has NO helpers with IRONING skill -> REFUSE.
    world_no_ironing = WorldState(
        helpers=[
            h.model_copy(update={"skills": h.skills - {Skill.IRONING}})
            for h in world.helpers
            if h.skills - {Skill.IRONING}
        ],
        households=world.households,
        history=world.history,
    )
    res_no_helper = run_baseline(
        "Ironing Wednesday afternoon",
        world_no_ironing,
        MONDAY,
        household_id="HH1",
    )
    assert res_no_helper.outcome == AgentOutcome.REFUSE
    assert res_no_helper.refusal_reason is not None
    assert "NO_FEASIBLE_HELPER" in res_no_helper.refusal_reason
    assert res_no_helper.bookings == []


def test_parser_handles_explicit_times_comma_days_and_refuses_hinglish_or_ambiguous() -> None:
    parsed = parse_request("Cook dinner for 3 on Mon, Wed and Fri 7 to 9 pm")
    assert parsed.outcome == AgentOutcome.ASSIGN
    assert len(parsed.intents) == 1
    intent = parsed.intents[0]
    assert intent.type == TaskType.COOKING
    assert intent.details == "dinner"
    assert intent.people_count == 3
    assert intent.days == ["monday", "wednesday", "friday"]
    assert intent.start_time == time(19, 0)
    assert intent.end_time == time(21, 0)

    # Ambiguous request -> REFUSE UNPARSEABLE (baseline cannot CLARIFY).
    amb = parse_request("Cook dinner sometime")
    assert amb.outcome == AgentOutcome.REFUSE
    assert amb.refusal_reason is not None
    assert "UNPARSEABLE" in amb.refusal_reason

    # Hinglish request -> REFUSE UNPARSEABLE.
    hinglish = parse_request("Kal subah kitchen safai karna hai")
    assert hinglish.outcome == AgentOutcome.REFUSE
    assert hinglish.refusal_reason is not None
    assert "UNPARSEABLE" in hinglish.refusal_reason

    # Explicit window too short for deep clean -> REFUSE WINDOW_TOO_SHORT in pipeline.
    world, _, _ = _seeded_world()
    short = run_baseline(
        "Deep clean the kitchen Saturday 9 to 11 am",
        world,
        MONDAY,
        household_id="HH1",
    )
    assert short.outcome == AgentOutcome.REFUSE
    assert short.refusal_reason is not None
    assert "WINDOW_TOO_SHORT" in short.refusal_reason


def test_assigner_prefers_continuity_then_lowest_booked_minutes() -> None:
    world, existing, _ = _seeded_world()
    parsed = parse_request("Clean the living room Tuesday morning")
    assert parsed.outcome == AgentOutcome.ASSIGN
    assert parsed.intents[0].time_word == TimeWord.MORNING

    # 1) When ONLY H1 has history with HH1 (even though H1 has 60 booked min and H9 has 0),
    # continuity takes precedence -> picks H1.
    world_only_h1 = WorldState(
        helpers=world.helpers,
        households=world.households,
        history=[
            ah for ah in world.history if not (ah.household_id == "HH1" and ah.helper_id != "H1")
        ],
    )
    res_continuity = run_baseline(
        "Clean the living room Tuesday morning",
        world_only_h1,
        MONDAY,
        household_id="HH1",
        existing_schedule=existing,
    )
    assert res_continuity.outcome == AgentOutcome.ASSIGN
    assert res_continuity.bookings[0].helper_id == "H1"

    # 2) In the full seeded world, both H1 (60 booked min) and H9 (0 booked min) served HH1 before,
    # so lowest booked minutes breaks the tie -> picks H9.
    res_fair = run_baseline(
        "Clean the living room Tuesday morning",
        world,
        MONDAY,
        household_id="HH1",
        existing_schedule=existing,
    )
    assert res_fair.outcome == AgentOutcome.ASSIGN
    assert res_fair.bookings[0].helper_id == "H9"

    # Direct assign_tasks call with empty tasks returns ASSIGN with empty bookings.
    empty_res = assign_tasks([], world)
    assert empty_res.outcome == AgentOutcome.ASSIGN
    assert empty_res.bookings == []
