"""Unit tests for Pydantic domain models."""

from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from homeops.models import (
    AgentOutcome,
    AgentResult,
    Area,
    Booking,
    Disruption,
    DisruptionKind,
    Helper,
    Skill,
    Task,
    TaskType,
    WorkingHours,
)

IST = ZoneInfo("Asia/Kolkata")


def test_working_hours_rejects_end_before_or_equal_start() -> None:
    with pytest.raises(ValidationError):
        WorkingHours(start=time(18, 0), end=time(9, 0))
    with pytest.raises(ValidationError):
        WorkingHours(start=time(9, 0), end=time(9, 0))


def test_helper_rejects_unknown_skill_and_invalid_weekday() -> None:
    with pytest.raises(ValidationError):
        Helper(
            id="H99",
            name="Test",
            skills={"plumbing"},
            areas={Area.HSR_LAYOUT},
            working_hours={0: WorkingHours(start=time(8, 0), end=time(17, 0))},
            daily_cap_minutes=360,
        )

    with pytest.raises(ValidationError):
        Helper(
            id="H99",
            name="Test",
            skills={Skill.CLEANING},
            areas={Area.HSR_LAYOUT},
            working_hours={7: WorkingHours(start=time(8, 0), end=time(17, 0))},
            daily_cap_minutes=360,
        )


def test_task_rejects_naive_datetimes_and_end_before_start() -> None:
    naive_start = datetime(2026, 12, 14, 8, 0)
    naive_end = datetime(2026, 12, 14, 12, 0)
    with pytest.raises(ValidationError, match="timezone-aware"):
        Task(
            id="T1",
            household_id="HH1",
            type=TaskType.CLEANING,
            duration_min=60,
            required_skills={Skill.CLEANING},
            window_start=naive_start,
            window_end=naive_end,
            source_request_id="REQ1",
        )

    aware_start = datetime(2026, 12, 14, 12, 0, tzinfo=IST)
    aware_end = datetime(2026, 12, 14, 8, 0, tzinfo=IST)
    with pytest.raises(ValidationError, match="window_end"):
        Task(
            id="T1",
            household_id="HH1",
            type=TaskType.CLEANING,
            duration_min=60,
            required_skills={Skill.CLEANING},
            window_start=aware_start,
            window_end=aware_end,
            source_request_id="REQ1",
        )


def test_booking_and_disruption_reject_bad_intervals_and_naive_datetimes() -> None:
    start = datetime(2026, 12, 14, 10, 0, tzinfo=IST)
    earlier = datetime(2026, 12, 14, 9, 0, tzinfo=IST)

    with pytest.raises(ValidationError, match="after start"):
        Booking(id="B1", task_id="T1", helper_id="H1", start=start, end=earlier)

    with pytest.raises(ValidationError, match="timezone-aware"):
        Disruption(
            id="D1",
            kind=DisruptionKind.HELPER_UNAVAILABLE,
            helper_id="H1",
            start=datetime(2026, 12, 14, 8, 0),
            end=datetime(2026, 12, 14, 18, 0),
            raw_text="Priya called in sick",
        )


def test_agent_result_validates() -> None:
    res = AgentResult(
        outcome=AgentOutcome.CLARIFY,
        clarifying_question="What time of day works best for dinner?",
        trace_id="trace-1",
    )
    assert res.outcome == AgentOutcome.CLARIFY
    assert res.bookings == []
