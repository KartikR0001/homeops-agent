"""Unit tests for homeops/time_rules.py."""

from __future__ import annotations

from datetime import date, time

import pytest
from pydantic import ValidationError

from homeops.catalog import load_catalog
from homeops.models import Skill, TaskType
from homeops.time_rules import IST, TaskIntent, TimeWord, WindowTooShortError, expand_intent

MONDAY = date(2026, 12, 14)


def test_saturday_morning_deep_clean() -> None:
    catalog = load_catalog()
    intent = TaskIntent(
        type=TaskType.DEEP_CLEANING,
        details="kitchen",
        days=["Saturday"],
        time_word=TimeWord.MORNING,
    )
    tasks = expand_intent(intent, MONDAY, catalog)
    assert len(tasks) == 1
    task = tasks[0]
    assert task.duration_min == 180
    assert task.required_skills == {Skill.DEEP_CLEANING}
    assert task.window_start.date() == date(2026, 12, 19)
    assert task.window_start.time() == time(8, 0)
    assert task.window_end.time() == time(12, 0)
    assert task.window_start.tzinfo == IST
    assert task.recurrence_label is None


def test_tuesdays_and_fridays_laundry() -> None:
    catalog = load_catalog()
    intent = TaskIntent(
        type=TaskType.LAUNDRY,
        days=["Tuesdays", "Fridays"],
        time_word=TimeWord.AFTERNOON,
    )
    tasks = expand_intent(intent, MONDAY, catalog)
    assert len(tasks) == 2
    assert [t.window_start.date() for t in tasks] == [date(2026, 12, 15), date(2026, 12, 18)]
    assert all(t.window_start.time() == time(12, 0) for t in tasks)
    assert all(t.window_end.time() == time(16, 0) for t in tasks)
    assert all(t.recurrence_label == "Tue,Fri" for t in tasks)


def test_weekdays_evening_cooking_for_4() -> None:
    catalog = load_catalog()
    intent = TaskIntent(
        type=TaskType.COOKING,
        details="dinner",
        days=["weekdays"],
        time_word=TimeWord.EVENING,
        people_count=4,
    )
    tasks = expand_intent(intent, MONDAY, catalog)
    assert len(tasks) == 5
    assert [t.window_start.weekday() for t in tasks] == [0, 1, 2, 3, 4]
    assert all(t.duration_min == 80 for t in tasks)
    assert all(t.window_start.time() == time(17, 0) for t in tasks)
    assert all(t.window_end.time() == time(21, 0) for t in tasks)
    assert all(t.recurrence_label == "Mon-Fri" for t in tasks)


def test_explicit_7_to_9_pm_and_daily() -> None:
    catalog = load_catalog()
    intent = TaskIntent(
        type=TaskType.DISHWASHING,
        details="after_meal",
        days=["daily"],
        start_time=time(19, 0),
        end_time=time(21, 0),
    )
    tasks = expand_intent(intent, MONDAY, catalog)
    assert len(tasks) == 7
    assert [t.window_start.weekday() for t in tasks] == [0, 1, 2, 3, 4, 5, 6]
    assert all(t.window_start.time() == time(19, 0) for t in tasks)
    assert all(t.window_end.time() == time(21, 0) for t in tasks)
    assert all(t.recurrence_label == "Daily" for t in tasks)


def test_window_too_short_for_deep_clean_rejected() -> None:
    catalog = load_catalog()
    # Kitchen deep clean takes 180 min; 09:00-11:00 is only 120 min.
    intent = TaskIntent(
        type=TaskType.DEEP_CLEANING,
        details="kitchen",
        days=["saturday"],
        start_time=time(9, 0),
        end_time=time(11, 0),
    )
    with pytest.raises(WindowTooShortError) as exc_info:
        expand_intent(intent, MONDAY, catalog)
    assert exc_info.value.code == "WINDOW_TOO_SHORT"
    assert exc_info.value.window_minutes == 120
    assert exc_info.value.duration_minutes == 180

    # Exact fit (180 min in 09:00-12:00) succeeds.
    exact_fit = TaskIntent(
        type=TaskType.DEEP_CLEANING,
        details="kitchen",
        days=["saturday"],
        start_time=time(9, 0),
        end_time=time(12, 0),
    )
    assert len(expand_intent(exact_fit, MONDAY, catalog)) == 1


def test_week_boundaries_month_year_rollover_and_non_monday_rejected() -> None:
    catalog = load_catalog()
    # Year-boundary week: Mon 2026-12-28 .. Sun 2027-01-03
    year_end_monday = date(2026, 12, 28)
    daily_intent = TaskIntent(
        type=TaskType.CLEANING,
        days=["daily"],
        time_word=TimeWord.MORNING,
    )
    tasks = expand_intent(daily_intent, year_end_monday, catalog)
    assert [t.window_start.date() for t in tasks] == [
        date(2026, 12, 28),
        date(2026, 12, 29),
        date(2026, 12, 30),
        date(2026, 12, 31),
        date(2027, 1, 1),
        date(2027, 1, 2),
        date(2027, 1, 3),
    ]

    # Non-Monday week_start is rejected.
    with pytest.raises(ValueError, match="Monday"):
        expand_intent(daily_intent, date(2026, 12, 15), catalog)


def test_task_intent_validation_errors() -> None:
    with pytest.raises(ValidationError):
        TaskIntent(type=TaskType.CLEANING, days=["funday"], time_word=TimeWord.MORNING)

    with pytest.raises(ValidationError):
        TaskIntent(type=TaskType.CLEANING, days=["monday"])

    with pytest.raises(ValidationError):
        TaskIntent(
            type=TaskType.CLEANING,
            days=["monday"],
            time_word=TimeWord.MORNING,
            start_time=time(8, 0),
            end_time=time(10, 0),
        )

    with pytest.raises(ValidationError):
        TaskIntent(
            type=TaskType.CLEANING,
            days=["monday"],
            start_time=time(11, 0),
            end_time=time(9, 0),
        )
