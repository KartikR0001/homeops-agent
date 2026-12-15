"""Deterministic seed world generator for HomeOps Agent."""

from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy import delete
from sqlalchemy.orm import Session

from homeops.catalog import load_catalog
from homeops.db import (
    AgentResultRow,
    ApprovalRequestRow,
    AssignmentHistoryRow,
    BookingRow,
    DisruptionRow,
    HelperRow,
    HouseholdRow,
    OutboxMessageRow,
    TaskRow,
    create_db_engine,
    create_session_factory,
    init_db,
)
from homeops.models import (
    Area,
    AssignmentHistory,
    Booking,
    BookingStatus,
    Helper,
    Household,
    Skill,
    Task,
    TaskType,
    WorkingHours,
)

IST = ZoneInfo("Asia/Kolkata")


class SeededWorld(BaseModel):
    """Container summarizing the deterministically seeded world."""

    week_start: date
    seed: int
    helpers: list[Helper]
    households: list[Household]
    history: list[AssignmentHistory]
    tasks: list[Task]
    bookings: list[Booking]


def _default_working_hours(
    days: list[int],
    start: time = time(7, 0),
    end: time = time(20, 0),
) -> dict[int, WorkingHours]:
    return {d: WorkingHours(start=start, end=end) for d in days}


def _build_helpers() -> list[Helper]:
    mon_sat = [0, 1, 2, 3, 4, 5]
    all_week = [0, 1, 2, 3, 4, 5, 6]
    return [
        Helper(
            id="H1",
            name="Priya S",
            skills={Skill.CLEANING, Skill.DEEP_CLEANING, Skill.DISHWASHING},
            areas={Area.HSR_LAYOUT},
            working_hours=_default_working_hours(mon_sat, time(7, 30), time(18, 30)),
            daily_cap_minutes=360,
        ),
        Helper(
            id="H2",
            name="Priya K",
            skills={Skill.COOKING, Skill.DISHWASHING},
            areas={Area.KORAMANGALA},
            working_hours=_default_working_hours(all_week, time(7, 0), time(21, 0)),
            daily_cap_minutes=360,
        ),
        Helper(
            id="H3",
            name="Lakshmi Devi",
            skills={Skill.COOKING},
            areas={Area.HSR_LAYOUT},
            working_hours=_default_working_hours(all_week, time(7, 0), time(21, 0)),
            daily_cap_minutes=360,
        ),
        Helper(
            id="H4",
            name="Anitha Rao",
            skills={Skill.CLEANING, Skill.LAUNDRY, Skill.IRONING},
            areas={Area.HSR_LAYOUT, Area.KORAMANGALA},
            working_hours=_default_working_hours(mon_sat, time(8, 0), time(19, 0)),
            daily_cap_minutes=360,
        ),
        Helper(
            id="H5",
            name="Kavitha Nair",
            skills={Skill.CLEANING, Skill.DEEP_CLEANING},
            areas={Area.KORAMANGALA},
            working_hours=_default_working_hours(mon_sat, time(8, 0), time(18, 0)),
            daily_cap_minutes=360,
        ),
        Helper(
            id="H6",
            name="Meena Kumari",
            skills={Skill.COOKING, Skill.CLEANING},
            areas={Area.HSR_LAYOUT, Area.KORAMANGALA},
            working_hours=_default_working_hours(all_week, time(7, 0), time(21, 0)),
            daily_cap_minutes=420,
        ),
        Helper(
            id="H7",
            name="Savita Gowda",
            skills={Skill.LAUNDRY, Skill.IRONING},
            areas={Area.HSR_LAYOUT},
            working_hours=_default_working_hours(mon_sat, time(8, 0), time(17, 0)),
            daily_cap_minutes=300,
        ),
        Helper(
            id="H8",
            name="Rekha Patil",
            skills={Skill.COOKING},
            areas={Area.KORAMANGALA},
            working_hours=_default_working_hours(all_week, time(7, 30), time(21, 0)),
            daily_cap_minutes=360,
        ),
        Helper(
            id="H9",
            name="Sunita Verma",
            skills={Skill.CLEANING, Skill.DISHWASHING},
            areas={Area.HSR_LAYOUT},
            working_hours=_default_working_hours(all_week, time(7, 0), time(19, 0)),
            daily_cap_minutes=360,
        ),
        Helper(
            id="H10",
            name="Deepa Hegde",
            skills={Skill.DEEP_CLEANING, Skill.LAUNDRY, Skill.IRONING},
            areas={Area.KORAMANGALA},
            working_hours=_default_working_hours(mon_sat, time(8, 0), time(18, 0)),
            daily_cap_minutes=360,
        ),
    ]


def _build_households() -> list[Household]:
    return [
        Household(
            id="HH1",
            name="Sharma Family",
            area=Area.HSR_LAYOUT,
            address_label="HSR Sector 2, 14th Main",
        ),
        Household(
            id="HH2",
            name="Iyer Residence",
            area=Area.HSR_LAYOUT,
            address_label="HSR Sector 1, 27th Main",
        ),
        Household(
            id="HH3",
            name="Menon Home",
            area=Area.HSR_LAYOUT,
            address_label="HSR Sector 3, 9th Cross",
        ),
        Household(
            id="HH4",
            name="Gupta Household",
            area=Area.HSR_LAYOUT,
            address_label="HSR Sector 7, 19th Main",
        ),
        Household(
            id="HH5",
            name="Reddy Villa",
            area=Area.KORAMANGALA,
            address_label="Koramangala 4th Block, 80ft Rd",
        ),
        Household(
            id="HH6",
            name="Desai Apartment",
            area=Area.KORAMANGALA,
            address_label="Koramangala 6th Block, 5th Cross",
        ),
        Household(
            id="HH7",
            name="Joshi Flat",
            area=Area.KORAMANGALA,
            address_label="Koramangala 1st Block, Jakkasandra",
        ),
        Household(
            id="HH8",
            name="Kulkarni Home",
            area=Area.KORAMANGALA,
            address_label="Koramangala 8th Block, 20th Main",
        ),
    ]


def _build_history(
    rng: random.Random,
    helpers: list[Helper],
    households: list[Household],
) -> list[AssignmentHistory]:
    history: list[AssignmentHistory] = []
    # Fixed anchor pairs for continuity tests + deterministic extra pairs from RNG
    anchor_pairs = [
        ("HH1", "H1", 8),
        ("HH1", "H3", 6),
        ("HH2", "H4", 5),
        ("HH3", "H9", 4),
        ("HH5", "H2", 7),
        ("HH5", "H5", 5),
        ("HH6", "H6", 6),
        ("HH7", "H8", 4),
    ]
    seen: set[tuple[str, str]] = set()
    for hh_id, h_id, count in anchor_pairs:
        history.append(AssignmentHistory(household_id=hh_id, helper_id=h_id, times_served=count))
        seen.add((hh_id, h_id))

    for hh in households:
        eligible = [h for h in helpers if hh.area in h.areas]
        chosen = rng.sample(eligible, k=min(2, len(eligible)))
        for helper in chosen:
            if (hh.id, helper.id) not in seen:
                history.append(
                    AssignmentHistory(
                        household_id=hh.id,
                        helper_id=helper.id,
                        times_served=rng.randint(1, 5),
                    )
                )
                seen.add((hh.id, helper.id))
    return history


def _ist_dt(day: date, t: time) -> datetime:
    return datetime.combine(day, t, tzinfo=IST)


def _build_initial_schedule(
    week_start: date,
) -> tuple[list[Task], list[Booking]]:
    catalog = load_catalog()

    specs = [
        # (task_id, booking_id, hh_id, helper_id, day_offset, win_start, win_end,
        #  book_start, task_type, details, people_count)
        (
            "T_SEED_1",
            "B_SEED_1",
            "HH1",
            "H1",
            0,  # Monday
            time(8, 0),
            time(12, 0),
            time(8, 30),
            TaskType.CLEANING,
            "daily",
            None,
        ),
        (
            "T_SEED_2",
            "B_SEED_2",
            "HH1",
            "H3",
            0,  # Monday
            time(17, 0),
            time(21, 0),
            time(18, 0),
            TaskType.COOKING,
            "dinner",
            4,
        ),
        (
            "T_SEED_3",
            "B_SEED_3",
            "HH2",
            "H4",
            1,  # Tuesday
            time(8, 0),
            time(12, 0),
            time(9, 0),
            TaskType.LAUNDRY,
            "wash_and_fold",
            None,
        ),
        (
            "T_SEED_4",
            "B_SEED_4",
            "HH5",
            "H2",
            2,  # Wednesday
            time(17, 0),
            time(21, 0),
            time(18, 30),
            TaskType.COOKING,
            "dinner",
            3,
        ),
        (
            "T_SEED_5",
            "B_SEED_5",
            "HH6",
            "H5",
            3,  # Thursday
            time(8, 0),
            time(12, 0),
            time(9, 0),
            TaskType.DEEP_CLEANING,
            "bathroom",
            None,
        ),
        (
            "T_SEED_6",
            "B_SEED_6",
            "HH7",
            "H8",
            4,  # Friday
            time(12, 0),
            time(16, 0),
            time(12, 30),
            TaskType.COOKING,
            "lunch",
            2,
        ),
    ]

    tasks: list[Task] = []
    bookings: list[Booking] = []
    for (
        task_id,
        booking_id,
        hh_id,
        helper_id,
        day_offset,
        win_start_t,
        win_end_t,
        book_start_t,
        task_type,
        details,
        people_count,
    ) in specs:
        day = week_start + timedelta(days=day_offset)
        resolved = catalog.resolve(task_type, details=details, people_count=people_count)
        book_start = _ist_dt(day, book_start_t)
        book_end = book_start + timedelta(minutes=resolved.duration_min)
        tasks.append(
            Task(
                id=task_id,
                household_id=hh_id,
                type=task_type,
                details=details,
                duration_min=resolved.duration_min,
                required_skills=resolved.required_skills,
                window_start=_ist_dt(day, win_start_t),
                window_end=_ist_dt(day, win_end_t),
                people_count=people_count,
                source_request_id="REQ_SEED",
            )
        )
        bookings.append(
            Booking(
                id=booking_id,
                task_id=task_id,
                helper_id=helper_id,
                start=book_start,
                end=book_end,
                status=BookingStatus.PLANNED,
            )
        )
    return tasks, bookings


def seed_world(session: Session, week_start: date, seed: int = 42) -> SeededWorld:
    """Clear existing state and populate a deterministic world for the given planning week."""
    rng = random.Random(seed)
    helpers = _build_helpers()
    households = _build_households()
    history = _build_history(rng, helpers, households)
    tasks, bookings = _build_initial_schedule(week_start)

    # Clear tables in FK-safe order
    session.execute(delete(OutboxMessageRow))
    session.execute(delete(AgentResultRow))
    session.execute(delete(ApprovalRequestRow))
    session.execute(delete(DisruptionRow))
    session.execute(delete(BookingRow))
    session.execute(delete(TaskRow))
    session.execute(delete(AssignmentHistoryRow))
    session.execute(delete(HouseholdRow))
    session.execute(delete(HelperRow))

    session.add_all([HelperRow.from_model(h) for h in helpers])
    session.add_all([HouseholdRow.from_model(hh) for hh in households])
    session.add_all([AssignmentHistoryRow.from_model(ah) for ah in history])
    session.add_all([TaskRow.from_model(t) for t in tasks])
    session.add_all([BookingRow.from_model(b) for b in bookings])
    session.commit()

    return SeededWorld(
        week_start=week_start,
        seed=seed,
        helpers=helpers,
        households=households,
        history=history,
        tasks=tasks,
        bookings=bookings,
    )


def format_world_summary(world: SeededWorld) -> str:
    """Format a human-readable summary of the seeded world."""
    lines: list[str] = [
        f"HomeOps Seeded World (week_start={world.week_start.isoformat()}, seed={world.seed})",
        "",
        f"Helpers ({len(world.helpers)}):",
    ]
    for h in world.helpers:
        skills = ", ".join(sorted(s.value for s in h.skills))
        areas = ", ".join(sorted(a.value for a in h.areas))
        lines.append(f"  - {h.id} {h.name}: skills=[{skills}] | areas=[{areas}]")

    lines.append("")
    lines.append(f"Households ({len(world.households)}):")
    for hh in world.households:
        lines.append(f"  - {hh.id} {hh.name} ({hh.area.value}) - {hh.address_label}")

    lines.append("")
    lines.append(f"Existing Bookings ({len(world.bookings)}):")
    task_by_id = {t.id: t for t in world.tasks}
    for b in world.bookings:
        t = task_by_id[b.task_id]
        lines.append(
            f"  - {b.id}: {b.helper_id} -> {t.household_id} "
            f"[{t.type.value}/{t.details}] "
            f"{b.start.strftime('%a %Y-%m-%d %H:%M')}-{b.end.strftime('%H:%M %Z')} "
            f"({b.status.value})"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    engine = create_db_engine("sqlite:///./homeops.db")
    init_db(engine)
    SessionFactory = create_session_factory(engine)
    with SessionFactory() as session:
        seeded = seed_world(session, week_start=date(2026, 12, 14), seed=42)
    print(format_world_summary(seeded))
