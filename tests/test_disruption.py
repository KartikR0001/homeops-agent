"""Offline FakeLLMClient tests for disruption parsing, rescheduling, and idempotency."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from homeops.agent.disruption import (
    affected_bookings,
    disruption_idempotency_hash,
    handle_disruption,
    parse_disruption,
    reschedule,
)
from homeops.agent.outbox import check_message_facts
from homeops.constraints import Schedule, WorldState, churn, validate_schedule
from homeops.db import (
    ApprovalRequestRow,
    BookingRow,
    DisruptionRow,
    OutboxMessageRow,
    create_db_engine,
    create_session_factory,
    init_db,
)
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
    Language,
    Skill,
    Task,
    TaskType,
    WorkingHours,
)
from homeops.seed import seed_world
from homeops.time_rules import IST

MONDAY = date(2026, 12, 14)
MON_7AM = datetime(2026, 12, 14, 7, 0, tzinfo=IST)


def _dt(hour: int, minute: int = 0, day_offset: int = 0) -> datetime:
    d = MONDAY + timedelta(days=day_offset)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=IST)


def _seeded() -> tuple[WorldState, Schedule]:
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
    return world, sched


def test_parse_disruption_ambiguous_priya_clarifies_and_priya_s_resolves() -> None:
    world, _ = _seeded()

    # "Priya" matches both Priya S (H1) and Priya K (H2) -> MUST return CLARIFY.
    fake_ambig = FakeLLMClient(
        [
            {
                "action": "submit_disruption",
                "kind": "helper_unavailable",
                "helper_name": "Priya",
                "start_day": "today",
                "time_scope": "full_day",
            }
        ]
    )
    res_ambig = parse_disruption("Priya called in sick today", world, MON_7AM, fake_ambig)
    assert res_ambig.outcome == AgentOutcome.CLARIFY
    assert res_ambig.disruption is None
    assert res_ambig.clarifying_question is not None
    assert "Priya S" in res_ambig.clarifying_question
    assert "Priya K" in res_ambig.clarifying_question

    # "Priya S" uniquely matches H1 and computes exact IST range in code from reference_time.
    fake_exact = FakeLLMClient(
        [
            {
                "action": "submit_disruption",
                "kind": "helper_unavailable",
                "helper_name": "Priya S",
                "start_day": "today",
                "end_day": "tomorrow",
                "time_scope": "full_day",
            }
        ]
    )
    res_exact = parse_disruption("Priya S is sick today and tomorrow", world, MON_7AM, fake_exact)
    assert res_exact.outcome == AgentOutcome.ASSIGN
    assert res_exact.disruption is not None
    assert res_exact.disruption.helper_id == "H1"
    assert res_exact.disruption.start == _dt(0, 0, day_offset=0)
    assert res_exact.disruption.end == _dt(23, 59, day_offset=1)
    assert res_exact.idempotency_hash == disruption_idempotency_hash(res_exact.disruption)


def test_parse_disruption_malformed_retries_once_then_refuses() -> None:
    world, _ = _seeded()
    fake = FakeLLMClient(["not json{{{", '{"action": "bogus"}'])
    res = parse_disruption("Priya S sick today", world, MON_7AM, fake)
    assert res.outcome == AgentOutcome.REFUSE
    assert res.refusal_reason is not None
    assert "MODEL_OUTPUT_INVALID" in res.refusal_reason
    assert res.stats.retries == 1
    assert len(fake.recorded_calls) == 2


def test_churn_zero_across_unavailable_cancel_and_add_disruptions() -> None:
    world, before = _seeded()

    # 1) helper_unavailable: Priya S (H1) sick Monday -> only B_SEED_1 affected; others frozen.
    dis_sick = Disruption(
        id="DIS_SICK_1",
        kind=DisruptionKind.HELPER_UNAVAILABLE,
        helper_id="H1",
        start=_dt(0, 0, 0),
        end=_dt(23, 59, 0),
        raw_text="Priya S called in sick today",
    )
    affected = affected_bookings(dis_sick, before)
    assert affected == {"B_SEED_1"}

    # Give invalid outbox draft to also exercise template fallback & fact check.
    fake_outbox = FakeLLMClient([{"text": "Wrong helper Rekha Patil will come Thu 15:00."}])
    res_sick = reschedule(dis_sick, world, before, fake_outbox)
    after_sick = Schedule.from_bookings_and_tasks(res_sick.bookings, res_sick.tasks)
    assert res_sick.outcome == AgentOutcome.ASSIGN
    assert validate_schedule(world, after_sick) == []
    assert churn(before, after_sick, affected) == 0
    # Only HH1 (the affected household) receives an outbox message.
    assert [m.household_id for m in res_sick.messages] == ["HH1"]
    replaced_b1 = next(b for b in res_sick.bookings if b.id == "B_SEED_1")
    assert replaced_b1.helper_id != "H1"
    assert replaced_b1.start == _dt(8, 30, 0)
    assert check_message_facts(
        res_sick.messages[0].text, [replaced_b1], world, allowed_mentioned_helper_ids={"H1"}
    ).ok

    # 2) household_cancel: HH1 cancels Monday evening -> only B_SEED_2 cancelled; churn == 0.
    dis_cancel = Disruption(
        id="DIS_CANCEL_1",
        kind=DisruptionKind.HOUSEHOLD_CANCEL,
        household_id="HH1",
        start=_dt(17, 0, 0),
        end=_dt(21, 0, 0),
        raw_text="HH1 cancelled today evening booking",
    )
    aff_cancel = affected_bookings(dis_cancel, before)
    assert aff_cancel == {"B_SEED_2"}
    res_cancel = reschedule(
        dis_cancel,
        world,
        before,
        FakeLLMClient([{"text": "Your Monday evening cooking booking has been cancelled."}]),
    )
    after_cancel = Schedule.from_bookings_and_tasks(res_cancel.bookings, res_cancel.tasks)
    assert validate_schedule(world, after_cancel) == []
    assert churn(before, after_cancel, aff_cancel) == 0
    cancelled_b2 = next(b for b in res_cancel.bookings if b.id == "B_SEED_2")
    assert cancelled_b2.status == BookingStatus.CANCELLED
    assert [m.household_id for m in res_cancel.messages] == ["HH1"]

    # 3) household_add: HH1 adds extra dishwashing today afternoon -> existing frozen, churn 0.
    dis_add = Disruption(
        id="DIS_ADD_1",
        kind=DisruptionKind.HOUSEHOLD_ADD,
        household_id="HH1",
        start=_dt(12, 0, 0),
        end=_dt(16, 0, 0),
        raw_text="HH1 needs extra dishwashing today afternoon",
    )
    assert affected_bookings(dis_add, before) == set()
    res_add = reschedule(
        dis_add,
        world,
        before,
        FakeLLMClient([{"text": "Invalid draft to trigger template"}]),
    )
    after_add = Schedule.from_bookings_and_tasks(res_add.bookings, res_add.tasks)
    assert res_add.outcome == AgentOutcome.ASSIGN
    assert validate_schedule(world, after_add) == []
    assert churn(before, after_add, set()) == 0
    assert len(res_add.bookings) == len(before.entries) + 1
    assert [m.household_id for m in res_add.messages] == ["HH1"]


def test_no_available_replacement_drops_task_honestly_with_task_dropped_approval() -> None:
    # Single-helper world: when H1 calls in sick, no replacement exists -> step (d) drops honestly.
    solo_helper = Helper(
        id="H_SOLO",
        name="Priya S",
        skills={Skill.DEEP_CLEANING},
        areas={Area.HSR_LAYOUT},
        working_hours={0: WorkingHours(start=_dt(8, 0).time(), end=_dt(18, 0).time())},
        daily_cap_minutes=360,
    )
    hh = Household(id="HH1", name="Sharma Family", area=Area.HSR_LAYOUT, address_label="HSR S2")
    world = WorldState(
        helpers=[solo_helper],
        households=[hh],
        history=[AssignmentHistory(household_id="HH1", helper_id="H_SOLO", times_served=3)],
    )
    task = Task(
        id="T_SOLO",
        household_id="HH1",
        type=TaskType.DEEP_CLEANING,
        details="kitchen",
        duration_min=180,
        required_skills={Skill.DEEP_CLEANING},
        window_start=_dt(8, 0, 0),
        window_end=_dt(12, 0, 0),
        source_request_id="REQ_1",
    )
    booking = Booking(
        id="B_SOLO",
        task_id="T_SOLO",
        helper_id="H_SOLO",
        start=_dt(8, 0, 0),
        end=_dt(11, 0, 0),
        status=BookingStatus.PLANNED,
    )
    before = Schedule.from_bookings_and_tasks([booking], [task])
    disruption = Disruption(
        id="DIS_DROP",
        kind=DisruptionKind.HELPER_UNAVAILABLE,
        helper_id="H_SOLO",
        start=_dt(0, 0, 0),
        end=_dt(23, 59, 0),
        raw_text="Priya S called in sick today",
    )

    fake = FakeLLMClient(
        [
            {
                "text": (
                    "Sorry, Priya S is unavailable today and no replacement helper is available "
                    "for your deep cleaning."
                )
            }
        ]
    )
    res = reschedule(disruption, world, before, fake)
    after = Schedule.from_bookings_and_tasks(res.bookings, res.tasks)

    assert validate_schedule(world, after) == []
    assert churn(before, after, {"B_SOLO"}) == 0
    assert res.bookings[0].status == BookingStatus.CANCELLED
    assert len(res.approvals) == 1
    assert res.approvals[0].reasons == ["TASK_DROPPED"]
    assert res.approvals[0].proposed_bookings == []
    assert len(res.messages) == 1
    assert res.messages[0].household_id == "HH1"
    assert "no replacement" in res.messages[0].text.lower()


def test_late_helper_30min_shifts_only_that_booking_and_only_if_window_allows() -> None:
    helper = Helper(
        id="H1",
        name="Priya S",
        skills={Skill.CLEANING},
        areas={Area.HSR_LAYOUT},
        working_hours={0: WorkingHours(start=_dt(8, 0).time(), end=_dt(18, 0).time())},
        daily_cap_minutes=360,
    )
    hh1 = Household(id="HH1", name="Sharma Family", area=Area.HSR_LAYOUT, address_label="HSR S2")
    hh2 = Household(id="HH2", name="Mehta Family", area=Area.HSR_LAYOUT, address_label="HSR S3")
    world = WorldState(
        helpers=[helper],
        households=[hh1, hh2],
        history=[
            AssignmentHistory(household_id="HH1", helper_id="H1", times_served=5),
            AssignmentHistory(household_id="HH2", helper_id="H1", times_served=5),
        ],
    )

    # Case 1: Window allows +30 min shift on B1 (08:30-09:30 -> 09:00-10:00); B2 stays frozen.
    t1_wide = Task(
        id="T1",
        household_id="HH1",
        type=TaskType.CLEANING,
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=_dt(8, 0, 0),
        window_end=_dt(12, 0, 0),
        source_request_id="R",
    )
    t2_later = Task(
        id="T2",
        household_id="HH2",
        type=TaskType.CLEANING,
        duration_min=60,
        required_skills={Skill.CLEANING},
        window_start=_dt(12, 0, 0),
        window_end=_dt(16, 0, 0),
        source_request_id="R",
    )
    b1 = Booking(
        id="B1",
        task_id="T1",
        helper_id="H1",
        start=_dt(8, 30, 0),
        end=_dt(9, 30, 0),
        status=BookingStatus.PLANNED,
    )
    b2 = Booking(
        id="B2",
        task_id="T2",
        helper_id="H1",
        start=_dt(14, 0, 0),
        end=_dt(15, 0, 0),
        status=BookingStatus.PLANNED,
    )
    sched_wide = Schedule.from_bookings_and_tasks([b1, b2], [t1_wide, t2_later])
    dis_late = Disruption(
        id="DIS_LATE_1",
        kind=DisruptionKind.HELPER_LATE,
        helper_id="H1",
        start=_dt(7, 0, 0),
        end=_dt(23, 59, 0),
        raw_text="Priya S is running 30 minutes late today",
    )

    aff = affected_bookings(dis_late, sched_wide)
    assert aff == {"B1"}  # Only the immediate booking is affected; B2 is frozen.

    res_shift = reschedule(
        dis_late,
        world,
        sched_wide,
        FakeLLMClient([{"text": "Priya S is 30 min late and will arrive Mon 09:00-10:00."}]),
        delay_minutes=30,
    )
    after_shift = Schedule.from_bookings_and_tasks(res_shift.bookings, res_shift.tasks)
    assert validate_schedule(world, after_shift) == []
    assert churn(sched_wide, after_shift, aff) == 0
    b1_after = next(b for b in res_shift.bookings if b.id == "B1")
    b2_after = next(b for b in res_shift.bookings if b.id == "B2")
    assert b1_after.start == _dt(9, 0, 0)
    assert b1_after.end == _dt(10, 0, 0)
    assert b1_after.helper_id == "H1"
    assert b1_after.status == BookingStatus.PLANNED  # 30m <= 2h -> no approval needed
    assert b2_after == b2  # Completely untouched!
    assert [m.household_id for m in res_shift.messages] == ["HH1"]

    # Case 2: Tight window (08:30-09:30) does NOT allow a +30 min shift and no other helper exists.
    t1_tight = t1_wide.model_copy(
        update={"window_start": _dt(8, 30, 0), "window_end": _dt(9, 30, 0)}
    )
    sched_tight = Schedule.from_bookings_and_tasks([b1, b2], [t1_tight, t2_later])
    res_tight = reschedule(
        dis_late,
        world,
        sched_tight,
        FakeLLMClient([{"text": "Sorry, Priya S is late and no replacement is available."}]),
        delay_minutes=30,
    )
    after_tight = Schedule.from_bookings_and_tasks(res_tight.bookings, res_tight.tasks)
    assert validate_schedule(world, after_tight) == []
    assert churn(sched_tight, after_tight, {"B1"}) == 0
    b1_tight = next(b for b in res_tight.bookings if b.id == "B1")
    b2_tight = next(b for b in res_tight.bookings if b.id == "B2")
    assert b1_tight.status == BookingStatus.CANCELLED  # Never shifted outside window!
    assert b2_tight == b2
    assert any("TASK_DROPPED" in a.reasons for a in res_tight.approvals)


def test_disruption_idempotency_in_db_and_memory(tmp_path: Path) -> None:
    db_file = tmp_path / "idem.db"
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
        before = Schedule.from_bookings_and_tasks(seeded.bookings, seeded.tasks)

        parse_json = {
            "action": "submit_disruption",
            "kind": "helper_unavailable",
            "helper_name": "Priya S",
            "start_day": "today",
            "time_scope": "full_day",
        }
        fake = FakeLLMClient(
            [
                parse_json,
                {"text": "Invalid draft forces verified template"},
                parse_json,  # Second identical call should parse, hit idempotency hash, and no-op!
            ]
        )

        _, first_res = handle_disruption(
            "Priya S called in sick today",
            world,
            before,
            MON_7AM,
            fake,
            session=session,
        )
        assert len(first_res.messages) == 1
        disruptions_1 = session.scalars(select(DisruptionRow)).all()
        outbox_1 = session.scalars(select(OutboxMessageRow)).all()
        approvals_1 = session.scalars(select(ApprovalRequestRow)).all()
        bookings_1 = {
            r.id: (r.helper_id, r.start, r.end, r.status)
            for r in session.scalars(select(BookingRow)).all()
        }
        assert len(disruptions_1) == 1
        assert disruptions_1[0].idempotency_hash is not None

        # Replay exact same text and reference_time -> must NOT change anything!
        after_first = Schedule.from_bookings_and_tasks(first_res.bookings, first_res.tasks)
        _, second_res = handle_disruption(
            "Priya S called in sick today",
            world,
            after_first,
            MON_7AM,
            fake,
            session=session,
        )
        assert second_res.approvals == []
        assert second_res.messages == []
        assert len(session.scalars(select(DisruptionRow)).all()) == len(disruptions_1)
        assert len(session.scalars(select(OutboxMessageRow)).all()) == len(outbox_1)
        assert len(session.scalars(select(ApprovalRequestRow)).all()) == len(approvals_1)
        bookings_2 = {
            r.id: (r.helper_id, r.start, r.end, r.status)
            for r in session.scalars(select(BookingRow)).all()
        }
        assert bookings_2 == bookings_1


def test_hinglish_disruption_outbox_mentions_continuity_and_passes_fact_check() -> None:
    world, before = _seeded()
    # Ensure H9 (Deepa Hegde) has history with HH1 so continuity template fires in Hinglish!
    world_with_hist = world.model_copy(
        update={
            "history": [
                *world.history,
                AssignmentHistory(household_id="HH1", helper_id="H9", times_served=4),
            ]
        }
    )
    dis = Disruption(
        id="DIS_HI_1",
        kind=DisruptionKind.HELPER_UNAVAILABLE,
        helper_id="H1",
        start=_dt(0, 0, 0),
        end=_dt(23, 59, 0),
        raw_text="Priya S aaj bimaar hain",
    )
    # Hallucinated draft triggers Hinglish template fallback.
    res = reschedule(
        dis,
        world_with_hist,
        before,
        FakeLLMClient([{"text": "Wrong helper Rekha Patil at 14:00"}]),
        language_by_household={"HH1": Language.HINGLISH},
    )
    assert len(res.messages) == 1
    msg = res.messages[0]
    assert msg.language == Language.HINGLISH
    assert "Priya S aaj nahi aa payengi" in msg.text
    assert "jo pehle bhi aapke ghar aa chuki hain" in msg.text
    replaced_b1 = next(b for b in res.bookings if b.id == "B_SEED_1")
    assert check_message_facts(
        msg.text, [replaced_b1], world_with_hist, allowed_mentioned_helper_ids={"H1"}
    ).ok
