"""Unit tests for deterministic world seeding and SQLite persistence."""

from datetime import date
from pathlib import Path

from sqlalchemy import select

from homeops.db import (
    AssignmentHistoryRow,
    BookingRow,
    HelperRow,
    HouseholdRow,
    TaskRow,
    create_db_engine,
    create_session_factory,
    init_db,
)
from homeops.models import Area
from homeops.seed import SeededWorld, seed_world


def _seed_in_memory(week_start: date, seed: int) -> SeededWorld:
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        return seed_world(session, week_start=week_start, seed=seed)


def test_seed_is_deterministic() -> None:
    week = date(2026, 12, 14)
    w1 = _seed_in_memory(week, seed=42)
    w2 = _seed_in_memory(week, seed=42)
    assert w1.model_dump() == w2.model_dump()


def test_seed_constraints_and_ambiguity_setup() -> None:
    world = _seed_in_memory(date(2026, 12, 14), seed=42)
    assert len(world.helpers) == 10
    assert len(world.households) == 8
    assert len(world.bookings) >= 5

    priyas = [h for h in world.helpers if h.name.startswith("Priya")]
    assert len(priyas) == 2

    both_areas = [h for h in world.helpers if {Area.HSR_LAYOUT, Area.KORAMANGALA} <= h.areas]
    assert len(both_areas) == 2

    hsr_hh = [hh for hh in world.households if hh.area == Area.HSR_LAYOUT]
    krm_hh = [hh for hh in world.households if hh.area == Area.KORAMANGALA]
    assert len(hsr_hh) == 4
    assert len(krm_hh) == 4


def test_seed_world_loads_into_sqlite(tmp_path: Path) -> None:
    db_file = tmp_path / "test_homeops.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    session_factory = create_session_factory(engine)

    with session_factory() as session:
        seeded = seed_world(session, week_start=date(2026, 12, 14), seed=42)

    with session_factory() as session:
        helpers = [r.to_model() for r in session.scalars(select(HelperRow)).all()]
        households = [r.to_model() for r in session.scalars(select(HouseholdRow)).all()]
        history = [r.to_model() for r in session.scalars(select(AssignmentHistoryRow)).all()]
        tasks = [r.to_model() for r in session.scalars(select(TaskRow)).all()]
        bookings = [r.to_model() for r in session.scalars(select(BookingRow)).all()]

    assert len(helpers) == len(seeded.helpers)
    assert len(households) == len(seeded.households)
    assert len(history) == len(seeded.history)
    assert len(tasks) == len(seeded.tasks)
    assert len(bookings) == len(seeded.bookings)
    assert all(b.start.tzinfo is not None for b in bookings)
    assert all(t.window_start.tzinfo is not None for t in tasks)
