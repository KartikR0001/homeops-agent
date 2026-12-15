"""Offline FakeLLMClient tests for tools, assign_tasks, approvals, outbox, and run_agent."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from homeops.agent.approvals import apply_approval_gate, approve, reject
from homeops.agent.assign import assign_tasks
from homeops.agent.outbox import check_message_facts, generate_outbox_messages
from homeops.agent.pipeline import run_agent
from homeops.agent.tools import (
    FindAvailableHelpersInput,
    GetHouseholdHistoryInput,
    find_available_helpers,
    get_household_history,
)
from homeops.constraints import Schedule, WorldState, validate_schedule
from homeops.db import (
    AgentResultRow,
    ApprovalRequestRow,
    BookingRow,
    OutboxMessageRow,
    TaskRow,
    create_db_engine,
    create_session_factory,
    init_db,
)
from homeops.llm.client import FakeLLMClient, ToolCall
from homeops.models import (
    AgentOutcome,
    ApprovalStatus,
    Booking,
    BookingStatus,
    Skill,
    Task,
    TaskType,
)
from homeops.seed import SeededWorld, seed_world
from homeops.time_rules import IST

MONDAY = date(2026, 12, 14)


def _dt(hour: int, minute: int = 0, day_offset: int = 0) -> datetime:
    d = MONDAY + timedelta(days=day_offset)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=IST)


def _seeded() -> tuple[WorldState, Schedule, SeededWorld]:
    eng = create_db_engine("sqlite:///:memory:")
    init_db(eng)
    with create_session_factory(eng)() as s:
        seeded = seed_world(s, week_start=MONDAY, seed=42)
    world = WorldState(
        helpers=seeded.helpers,
        households=seeded.households,
        history=seeded.history,
    )
    sched = Schedule.from_bookings_and_tasks(seeded.bookings, seeded.tasks)
    return world, sched, seeded


def _two_overlapping_window_tasks() -> list[Task]:
    return [
        Task(
            id="TASK_1",
            household_id="HH1",
            type=TaskType.CLEANING,
            details="living_room",
            duration_min=60,
            required_skills={Skill.CLEANING},
            window_start=_dt(9, 0, day_offset=1),
            window_end=_dt(12, 0, day_offset=1),
            source_request_id="REQ_TEST",
        ),
        Task(
            id="TASK_2",
            household_id="HH1",
            type=TaskType.CLEANING,
            details="bathroom",
            duration_min=60,
            required_skills={Skill.CLEANING},
            window_start=_dt(9, 0, day_offset=1),
            window_end=_dt(12, 0, day_offset=1),
            source_request_id="REQ_TEST",
        ),
    ]


def test_tools_find_available_helpers_and_household_history() -> None:
    world, existing, _ = _seeded()
    tasks = _two_overlapping_window_tasks()

    out = find_available_helpers(
        FindAvailableHelpersInput(task_id="TASK_1"),
        world=world,
        tasks=tasks,
        committed_schedule=existing,
    )
    assert out.task_id == "TASK_1"
    helper_ids = {c.helper_id for c in out.candidates}
    # H1 (Priya S), H4, H6, H9 serve HSR Layout with CLEANING.
    assert {"H1", "H9"} <= helper_ids
    h1_cand = next(c for c in out.candidates if c.helper_id == "H1")
    assert h1_cand.served_household_before is True
    assert h1_cand.booked_minutes_this_week == 60.0
    assert len(h1_cand.free_slots) > 0

    hist = get_household_history(GetHouseholdHistoryInput(household_id="HH1"), world=world)
    assert hist.household_id == "HH1"
    assert any(item.helper_id == "H1" and item.times_served == 8 for item in hist.history)


def test_double_booking_caught_and_corrected_with_validator_on() -> None:
    world, existing, _ = _seeded()
    tasks = _two_overlapping_window_tasks()

    # Round 1: double-book H1 onto BOTH T1 and T2 at S1 (09:00-10:00).
    bad_round1 = {
        "assignments": [
            {"task": "T1", "helper": "H1", "slot": "S1"},
            {"task": "T2", "helper": "H1", "slot": "S1"},
        ]
    }
    # Round 2: move T2 to S3 (10:00-11:00, touching same home -> valid!).
    fixed_round2 = {
        "assignments": [
            {"task": "T1", "helper": "H1", "slot": "S1"},
            {"task": "T2", "helper": "H1", "slot": "S3"},
        ]
    }
    fake = FakeLLMClient([bad_round1, fixed_round2])
    trace: dict[str, object] = {}
    res = assign_tasks(
        tasks,
        world,
        fake,
        use_validator=True,
        existing_schedule=existing,
        tool_mode="prefetch",
        trace_sink=trace,
    )

    assert res.outcome == AgentOutcome.ASSIGN
    assert len(res.bookings) == 2
    assert trace["rounds_used"] == 2
    assert "H1 overlaps: T1 and T2" in fake.recorded_calls[1]["messages"][-1]["content"]
    combined = Schedule.from_bookings_and_tasks(
        [*[e.booking for e in existing.entries], *res.bookings],
        [*[e.task for e in existing.entries if e.task is not None], *tasks],
    )
    assert validate_schedule(world, combined) == []


def test_persistent_double_booking_after_3_rounds_is_partly_refused() -> None:
    world, existing, _ = _seeded()
    tasks = _two_overlapping_window_tasks()

    # Model keeps double-booking H1 on S1 across all 3 rounds.
    bad = {
        "assignments": [
            {"task": "T1", "helper": "H1", "slot": "S1"},
            {"task": "T2", "helper": "H1", "slot": "S1"},
        ]
    }
    fake = FakeLLMClient([bad, bad, bad])
    trace: dict[str, object] = {}
    res = assign_tasks(
        tasks,
        world,
        fake,
        use_validator=True,
        existing_schedule=existing,
        tool_mode="prefetch",
        trace_sink=trace,
    )

    assert res.outcome == AgentOutcome.REFUSE
    assert res.refusal_reason is not None
    assert "NO_VALID_ASSIGNMENT" in res.refusal_reason
    assert "TASK_2" in res.refusal_reason
    # Only the valid subset (TASK_1) is committed; never commits the overlapping TASK_2.
    assert [b.task_id for b in res.bookings] == ["TASK_1"]
    assert trace["rounds_used"] == 3
    combined = Schedule.from_bookings_and_tasks(
        [*[e.booking for e in existing.entries], *res.bookings],
        [*[e.task for e in existing.entries if e.task is not None], *tasks],
    )
    assert validate_schedule(world, combined) == []


def test_use_validator_false_lets_double_booking_through() -> None:
    world, existing, _ = _seeded()
    tasks = _two_overlapping_window_tasks()

    bad = {
        "assignments": [
            {"task": "T1", "helper": "H1", "slot": "S1"},
            {"task": "T2", "helper": "H1", "slot": "S1"},
        ]
    }
    fake = FakeLLMClient([bad])
    res = assign_tasks(
        tasks,
        world,
        fake,
        use_validator=False,
        existing_schedule=existing,
        tool_mode="prefetch",
    )

    assert res.outcome == AgentOutcome.ASSIGN
    assert len(res.bookings) == 2
    assert len(fake.recorded_calls) == 1
    combined = Schedule.from_bookings_and_tasks(
        [*[e.booking for e in existing.entries], *res.bookings],
        [*[e.task for e in existing.entries if e.task is not None], *tasks],
    )
    # Validator off actually let the overlap violation through!
    assert any(v.code.value == "OVERLAP" for v in validate_schedule(world, combined))


def test_unknown_short_id_is_rejected() -> None:
    world, existing, _ = _seeded()
    tasks = [_two_overlapping_window_tasks()[0]]

    unoffered = {
        "assignments": [
            {"task": "T1", "helper": "H99", "slot": "S99"},
        ]
    }
    fake = FakeLLMClient([unoffered, unoffered, unoffered])
    res = assign_tasks(
        tasks,
        world,
        fake,
        use_validator=True,
        existing_schedule=existing,
        tool_mode="prefetch",
    )

    assert res.outcome == AgentOutcome.REFUSE
    assert res.bookings == []
    assert res.refusal_reason is not None
    assert "NO_VALID_ASSIGNMENT" in res.refusal_reason
    assert "Rejected unoffered assignment" in fake.recorded_calls[1]["messages"][-1]["content"]


def test_native_tool_mode_and_hard_cap() -> None:
    world, existing, _ = _seeded()
    tasks = [_two_overlapping_window_tasks()[0]]

    fake = FakeLLMClient(
        [
            [ToolCall(name="find_available_helpers", arguments={"task_id": "T1"})],
            [ToolCall(name="get_household_history", arguments={"household_id": "HH1"})],
            [
                ToolCall(
                    name="propose_assignments",
                    arguments={"assignments": [{"task": "T1", "helper": "H1", "slot": "S1"}]},
                )
            ],
        ]
    )
    trace: dict[str, object] = {}
    res = assign_tasks(
        tasks,
        world,
        fake,
        use_validator=True,
        existing_schedule=existing,
        tool_mode="native",
        trace_sink=trace,
    )
    assert res.outcome == AgentOutcome.ASSIGN
    assert len(res.bookings) == 1
    assert res.bookings[0].helper_id == "H1"
    assert len(trace["tool_calls"]) == 3  # type: ignore[arg-type]


def test_native_tool_mode_enforces_8_tool_call_hard_cap() -> None:
    world, existing, _ = _seeded()
    tasks = [_two_overlapping_window_tasks()[0]]

    # Model keeps calling tools repeatedly (9 turns); loop must stop at 8 tool calls and
    # fall back to a final structured AssignProposalResponse call.
    repeated_calls: list[list[ToolCall] | dict[str, object]] = [
        [ToolCall(name="find_available_helpers", arguments={"task_id": "T1"})] for _ in range(8)
    ]
    repeated_calls.append({"assignments": [{"task": "T1", "helper": "H1", "slot": "S1"}]})
    fake = FakeLLMClient(repeated_calls)
    trace: dict[str, object] = {}
    res = assign_tasks(
        tasks,
        world,
        fake,
        use_validator=True,
        existing_schedule=existing,
        tool_mode="native",
        trace_sink=trace,
    )
    assert res.outcome == AgentOutcome.ASSIGN
    assert len(res.bookings) == 1
    assert len(trace["tool_calls"]) == 8  # type: ignore[arg-type]
    assert fake.recorded_calls[-1]["mode"] == "structured"


def test_approval_gate_creates_pending_booking_and_approve_reject_revalidate(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "approvals.db"
    eng = create_db_engine(f"sqlite:///{db_file}")
    init_db(eng)
    sf = create_session_factory(eng)
    with sf() as session:
        seeded = seed_world(session, week_start=MONDAY, seed=42)

    world = WorldState(
        helpers=seeded.helpers,
        households=seeded.households,
        history=seeded.history,
    )
    # H7 (Savita Gowda) has never served HH1 -> triggers NEW_HELPER_FOR_HOUSEHOLD.
    laundry_task = Task(
        id="T_LAUNDRY_APR",
        household_id="HH1",
        type=TaskType.LAUNDRY,
        duration_min=60,
        required_skills={Skill.LAUNDRY},
        window_start=_dt(8, 0, day_offset=2),
        window_end=_dt(12, 0, day_offset=2),
        source_request_id="REQ_APR",
    )
    new_booking = Booking(
        id="B_LAUNDRY_APR",
        task_id="T_LAUNDRY_APR",
        helper_id="H7",
        start=_dt(9, 0, day_offset=2),
        end=_dt(10, 0, day_offset=2),
        status=BookingStatus.PLANNED,
    )
    gated, approvals = apply_approval_gate([new_booking], [laundry_task], world, id_prefix="APR_T")
    assert gated[0].status == BookingStatus.PENDING_APPROVAL
    assert len(approvals) == 1
    assert approvals[0].reasons == ["NEW_HELPER_FOR_HOUSEHOLD"]

    # Persist and test approve() promotes pending_approval -> planned after re-validation.
    with sf() as session:
        session.add(TaskRow.from_model(laundry_task))
        session.add(BookingRow.from_model(gated[0]))
        session.add(ApprovalRequestRow.from_model(approvals[0]))
        session.commit()

        dec = approve(session, approvals[0].id)
        assert dec.committed is True
        assert dec.status == ApprovalStatus.APPROVED
        updated_b = session.get(BookingRow, "B_LAUNDRY_APR")
        assert updated_b is not None and updated_b.status == "planned"

    # Now test reject() cancels a second pending booking.
    laundry_task2 = laundry_task.model_copy(update={"id": "T_LAUNDRY_APR2"})
    booking2 = new_booking.model_copy(
        update={
            "id": "B_LAUNDRY_APR2",
            "task_id": "T_LAUNDRY_APR2",
            "start": _dt(11, 0, day_offset=2),
            "end": _dt(12, 0, day_offset=2),
        }
    )
    gated2, approvals2 = apply_approval_gate(
        [booking2], [laundry_task2], world, id_prefix="APR_REJ"
    )
    with sf() as session:
        session.add(TaskRow.from_model(laundry_task2))
        session.add(BookingRow.from_model(gated2[0]))
        session.add(ApprovalRequestRow.from_model(approvals2[0]))
        session.commit()

        rej = reject(session, approvals2[0].id)
        assert rej.committed is True
        assert rej.status == ApprovalStatus.REJECTED
        cancelled_b = session.get(BookingRow, "B_LAUNDRY_APR2")
        assert cancelled_b is not None and cancelled_b.status == "cancelled"

    # Re-validation check: approve() must refuse to commit if a conflicting booking now exists.
    laundry_task3 = laundry_task.model_copy(update={"id": "T_LAUNDRY_APR3"})
    conflict_task = laundry_task.model_copy(update={"id": "T_LAUNDRY_CONFLICT"})
    pending_b3 = new_booking.model_copy(
        update={
            "id": "B_LAUNDRY_APR3",
            "task_id": "T_LAUNDRY_APR3",
            "start": _dt(9, 0, day_offset=3),
            "end": _dt(10, 0, day_offset=3),
        }
    )
    conflicting_planned = Booking(
        id="B_LAUNDRY_CONFLICT",
        task_id="T_LAUNDRY_CONFLICT",
        helper_id="H7",
        start=_dt(9, 30, day_offset=3),
        end=_dt(10, 30, day_offset=3),
        status=BookingStatus.PLANNED,
    )
    gated3, approvals3 = apply_approval_gate(
        [pending_b3], [laundry_task3], world, id_prefix="APR_CONF"
    )
    with sf() as session:
        session.add(TaskRow.from_model(laundry_task3))
        session.add(TaskRow.from_model(conflict_task))
        session.add(BookingRow.from_model(gated3[0]))
        session.add(BookingRow.from_model(conflicting_planned))
        session.add(ApprovalRequestRow.from_model(approvals3[0]))
        session.commit()

        blocked = approve(session, approvals3[0].id)
        assert blocked.committed is False
        assert blocked.status == ApprovalStatus.PENDING
        assert any(v.code.value == "OVERLAP" for v in blocked.violations)
        still_pending = session.get(BookingRow, "B_LAUNDRY_APR3")
        assert still_pending is not None and still_pending.status == "pending_approval"


def test_outbox_fact_check_catches_wrong_helper_name_and_falls_back() -> None:
    world, _, _ = _seeded()
    task = _two_overlapping_window_tasks()[0]
    booking = Booking(
        id="B_FACT_1",
        task_id=task.id,
        helper_id="H1",  # Priya S
        start=_dt(9, 0, day_offset=1),
        end=_dt(10, 0, day_offset=1),
        status=BookingStatus.PLANNED,
    )

    bad_check = check_message_facts(
        "Confirmed! Rekha Patil will clean your living room Tue 09:00-10:00.",
        [booking],
        world,
    )
    assert bad_check.ok is False
    assert any("Priya S" in e for e in bad_check.errors)
    assert any("Rekha Patil" in e for e in bad_check.errors)

    # Model hallucinates wrong helper name -> generate_outbox_messages falls back to template.
    fake = FakeLLMClient([{"text": "Confirmed: Rekha Patil on Tue 09:00-10:00!"}])
    outbox_trace: dict[str, object] = {}
    msgs = generate_outbox_messages(
        [booking],
        [task],
        world,
        "Clean living room Tuesday morning",
        MONDAY,
        fake,
        trace_sink=outbox_trace,
    )
    assert len(msgs) == 1
    assert outbox_trace["fallback_count"] == 1
    assert "Priya S" in msgs[0].text
    assert "Rekha Patil" not in msgs[0].text
    assert check_message_facts(msgs[0].text, [booking], world).ok is True


def test_run_agent_end_to_end_writes_trace_and_persists_in_one_transaction(tmp_path: Path) -> None:
    db_file = tmp_path / "e2e.db"
    traces_dir = tmp_path / "traces"
    eng = create_db_engine(f"sqlite:///{db_file}")
    init_db(eng)
    sf = create_session_factory(eng)
    with sf() as session:
        seeded = seed_world(session, week_start=MONDAY, seed=42)

    world = WorldState(
        helpers=seeded.helpers,
        households=seeded.households,
        history=seeded.history,
    )
    existing = Schedule.from_bookings_and_tasks(seeded.bookings, seeded.tasks)

    # 3 LLM calls: understand -> assign -> outbox
    fake = FakeLLMClient(
        [
            {
                "action": "submit_intents",
                "intents": [
                    {
                        "type": "laundry",
                        "details": "",
                        "days": ["wednesday"],
                        "time_word": "morning",
                    }
                ],
            },
            {
                "assignments": [
                    {"task": "T1", "helper": "H7", "slot": "S1"},
                ]
            },
            {
                "text": (
                    "HomeOps update: Savita Gowda booked for laundry "
                    "Wed 08:00-09:00 (pending approval)."
                )
            },
        ]
    )

    with sf() as session:
        res = run_agent(
            "Laundry Wednesday morning",
            world,
            MONDAY,
            fake,
            use_validator=True,
            household_id="HH1",
            existing_schedule=existing,
            session=session,
            tool_mode="prefetch",
            traces_dir=traces_dir,
            trace_id="trace_test_e2e",
        )

    assert res.outcome == AgentOutcome.ASSIGN
    assert len(res.bookings) == 1
    assert res.bookings[0].status == BookingStatus.PENDING_APPROVAL
    assert len(res.approvals) == 1
    assert len(res.messages) == 1

    # Trace JSON written with expected fields.
    trace_path = traces_dir / "trace_test_e2e.json"
    assert trace_path.exists()
    trace_data = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace_data["tool_mode"] == "prefetch"
    assert trace_data["use_validator"] is True
    assert len(trace_data["steps"]) == 5

    # All DB rows persisted atomically.
    with sf() as session:
        assert session.get(AgentResultRow, "trace_test_e2e") is not None
        assert len(session.scalars(select(ApprovalRequestRow)).all()) == 1
        assert len(session.scalars(select(OutboxMessageRow)).all()) == 1
        assert session.get(BookingRow, res.bookings[0].id) is not None
        assert session.get(TaskRow, res.tasks[0].id) is not None
