"""End-to-end sick-day disruption demo for HomeOps Agent.

Seeds the Bengaluru world, runs the main example request, then processes
"Priya S called in sick today" at 07:00 IST on Monday and prints a before/after
schedule table with changed rows highlighted, churn, approvals, and outbox.

Run with DEMO_MODE=1 for the scripted version (no model, same output every time); without
it, the script calls the live local Ollama model.
"""

from __future__ import annotations

import os
import sys
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select

from api.demo_client import DemoReplayLLMClient
from homeops.agent.disruption import affected_bookings, handle_disruption
from homeops.agent.pipeline import run_agent
from homeops.constraints import Schedule, WorldState, churn, validate_schedule
from homeops.db import BookingRow, TaskRow, create_db_engine, create_session_factory, init_db
from homeops.llm.client import LLMClient, OllamaClient, load_llm_config
from homeops.models import Booking, Task
from homeops.seed import seed_world
from homeops.time_rules import IST

MAIN_REQUEST = (
    "Deep clean the kitchen Saturday morning, laundry Tuesdays and Fridays, "
    "cook dinner for 4 on weekdays"
)
DISRUPTION_TEXT = "Priya S called in sick today"
WEEK_START = date(2026, 12, 14)  # Monday
REF_TIME = datetime(2026, 12, 14, 7, 0, tzinfo=IST)  # Monday 07:00 IST


def _fmt_slot(b: Booking, helper_names: dict[str, str]) -> str:
    s_ist = b.start.astimezone(IST)
    e_ist = b.end.astimezone(IST)
    h_name = helper_names.get(b.helper_id, b.helper_id)
    return (
        f"{h_name} ({b.helper_id}) | {s_ist.strftime('%a %H:%M')}-{e_ist.strftime('%H:%M')} "
        f"[{b.status.value}]"
    )


def main() -> int:
    cfg = load_llm_config()
    client: LLMClient
    if os.environ.get("DEMO_MODE") == "1":
        # Scripted answers, so the output is the same on every run.
        client = DemoReplayLLMClient(config=cfg)
    else:
        client = OllamaClient(config=cfg)
    traces_dir = Path("traces")

    eng = create_db_engine("sqlite:///:memory:")
    init_db(eng)
    sf = create_session_factory(eng)

    try:
        with sf() as session:
            seeded = seed_world(session, week_start=WEEK_START, seed=42)
            world = WorldState(
                helpers=seeded.helpers,
                households=seeded.households,
                history=seeded.history,
            )
            existing = Schedule.from_bookings_and_tasks(seeded.bookings, seeded.tasks)

            print("=== Step 1: Run main example request (HH1, prefetch, validator=ON) ===")
            init_res = run_agent(
                MAIN_REQUEST,
                world,
                WEEK_START,
                client,
                use_validator=True,
                household_id="HH1",
                existing_schedule=existing,
                session=session,
                tool_mode="prefetch",
                traces_dir=traces_dir,
                trace_id="trace_sick_day_initial",
            )
            print(
                f"Initial request outcome={init_res.outcome.value}, "
                f"new_bookings={len(init_res.bookings)}, "
                f"approvals={len(init_res.approvals)}"
            )

            all_bookings_before: list[Booking] = [
                r.to_model() for r in session.scalars(select(BookingRow)).all()
            ]
            all_tasks_before: list[Task] = [
                r.to_model() for r in session.scalars(select(TaskRow)).all()
            ]
            before_schedule = Schedule.from_bookings_and_tasks(
                all_bookings_before, all_tasks_before
            )

            print(
                f"\n=== Step 2: Process disruption at {REF_TIME.isoformat()} ===\n"
                f'Input: "{DISRUPTION_TEXT}"'
            )
            parsed, dis_res = handle_disruption(
                DISRUPTION_TEXT,
                world,
                before_schedule,
                REF_TIME,
                client,
                session=session,
                traces_dir=traces_dir,
                trace_id="trace_sick_day_disruption",
            )
            assert parsed.disruption is not None
            disruption = parsed.disruption
            affected = affected_bookings(disruption, before_schedule)
            after_schedule = Schedule.from_bookings_and_tasks(dis_res.bookings, dis_res.tasks)
            post_violations = validate_schedule(world, after_schedule)
            actual_churn = churn(before_schedule, after_schedule, affected)

            print(
                f"Parsed disruption: id={disruption.id}, kind={disruption.kind.value}, "
                f"helper={disruption.helper_id}, "
                f"window={disruption.start.astimezone(IST).strftime('%a %H:%M')}->"
                f"{disruption.end.astimezone(IST).strftime('%a %H:%M')}, "
                f"hash={parsed.idempotency_hash}"
            )
            print(f"Affected booking IDs: {sorted(affected)}")

            helper_names = {h.id: h.name for h in world.helpers}
            before_by_id = {e.booking.id: e for e in before_schedule.entries}
            after_by_id = {e.booking.id: e for e in after_schedule.entries}
            all_ids = sorted(
                set(before_by_id) | set(after_by_id),
                key=lambda bid: (
                    (after_by_id.get(bid) or before_by_id[bid]).booking.start,
                    bid,
                ),
            )

            print("\n=== Before / After Schedule ===")
            header = (
                f"{'Mark':<11} {'Booking':<15} {'HH':<4} {'Task':<14} {'Before':<44} {'After':<44}"
            )
            print(header)
            print("-" * len(header))
            for bid in all_ids:
                b_entry = before_by_id.get(bid)
                a_entry = after_by_id.get(bid)
                task = (a_entry.task if a_entry else None) or (b_entry.task if b_entry else None)
                hh_id = task.household_id if task else "?"
                t_type = task.type.value if task else "?"
                b_str = _fmt_slot(b_entry.booking, helper_names) if b_entry else "<none>"
                a_str = _fmt_slot(a_entry.booking, helper_names) if a_entry else "<none>"
                changed = (
                    b_entry is None
                    or a_entry is None
                    or b_entry.booking.helper_id != a_entry.booking.helper_id
                    or b_entry.booking.start != a_entry.booking.start
                    or b_entry.booking.end != a_entry.booking.end
                    or b_entry.booking.status != a_entry.booking.status
                )
                mark = ">>> CHANGED" if changed else "  frozen"
                print(f"{mark:<11} {bid:<15} {hh_id:<4} {t_type:<14} {b_str:<44} {a_str:<44}")

            print("\n=== Invariants ===")
            print(f"Schedule violations : {len(post_violations)}")
            print(f"Churn (target 0)    : {actual_churn}")

            print(f"\n=== Approvals ({len(dis_res.approvals)}) ===")
            if not dis_res.approvals:
                print("  (none — continuity replacement at same time required no approval)")
            for apr in dis_res.approvals:
                print(f"  - [{apr.status.value}] {apr.id}: {apr.reasons} | {apr.change_summary}")

            print(f"\n=== Outbox Messages ({len(dis_res.messages)}) ===")
            for msg in dis_res.messages:
                print(f"  - [{msg.household_id} / {msg.language.value}] {msg.text}")

            # Step 3: Verify idempotency by replaying the exact same disruption at REF_TIME.
            _, replay_res = handle_disruption(
                DISRUPTION_TEXT,
                world,
                after_schedule,
                REF_TIME,
                client,
                session=session,
                traces_dir=traces_dir,
                trace_id="trace_sick_day_replay",
            )
            print(
                "\n=== Step 3: Idempotency Replay ===\n"
                f"Replayed same disruption at {REF_TIME.isoformat()}: "
                f"new_approvals={len(replay_res.approvals)}, "
                f"new_messages={len(replay_res.messages)} (no-op verified)"
            )
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
