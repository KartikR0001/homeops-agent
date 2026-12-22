"""Time-window and recurrence expansion rules for Asia/Kolkata.

Deterministic expansion of structured TaskIntent objects into dated Tasks for a
single planning week (Monday 00:00 to Sunday 23:59 Asia/Kolkata).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator

from homeops.catalog import TaskCatalog
from homeops.models import Task, TaskType

IST = ZoneInfo("Asia/Kolkata")


class TimeWord(StrEnum):
    """Fixed time-of-day windows from DOMAIN_RULES.md."""

    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"


class TimeScope(StrEnum):
    """Time scope for a disruption interval."""

    FULL_DAY = "full_day"
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"
    EXPLICIT = "explicit"


class RelativeDayToken(StrEnum):
    """Relative or weekday tokens emitted by disruption parsing (never calendar dates)."""

    TODAY = "today"
    TOMORROW = "tomorrow"
    DAY_AFTER_TOMORROW = "day_after_tomorrow"
    MONDAY = "monday"
    TUESDAY = "tuesday"
    WEDNESDAY = "wednesday"
    THURSDAY = "thursday"
    FRIDAY = "friday"
    SATURDAY = "saturday"
    SUNDAY = "sunday"


TIME_WORD_BOUNDS: dict[TimeWord, tuple[time, time]] = {
    TimeWord.MORNING: (time(8, 0), time(12, 0)),
    TimeWord.AFTERNOON: (time(12, 0), time(16, 0)),
    TimeWord.EVENING: (time(17, 0), time(21, 0)),
}

_DAY_TOKEN_MAP: dict[str, tuple[int, ...]] = {
    "mon": (0,),
    "monday": (0,),
    "mondays": (0,),
    "tue": (1,),
    "tues": (1,),
    "tuesday": (1,),
    "tuesdays": (1,),
    "wed": (2,),
    "wednesday": (2,),
    "wednesdays": (2,),
    "thu": (3,),
    "thur": (3,),
    "thurs": (3,),
    "thursday": (3,),
    "thursdays": (3,),
    "fri": (4,),
    "friday": (4,),
    "fridays": (4,),
    "sat": (5,),
    "saturday": (5,),
    "saturdays": (5,),
    "sun": (6,),
    "sunday": (6,),
    "sundays": (6,),
    "weekday": (0, 1, 2, 3, 4),
    "weekdays": (0, 1, 2, 3, 4),
    "weekend": (5, 6),
    "weekends": (5, 6),
    "daily": (0, 1, 2, 3, 4, 5, 6),
    "everyday": (0, 1, 2, 3, 4, 5, 6),
    "every day": (0, 1, 2, 3, 4, 5, 6),
}

_SHORT_DAY_NAMES: dict[int, str] = {
    0: "Mon",
    1: "Tue",
    2: "Wed",
    3: "Thu",
    4: "Fri",
    5: "Sat",
    6: "Sun",
}


class WindowTooShortError(ValueError):
    """Raised when a TaskIntent's time window is shorter than the task duration."""

    code: str = "WINDOW_TOO_SHORT"

    def __init__(
        self,
        *,
        task_type: TaskType,
        window_minutes: int,
        duration_minutes: int,
    ) -> None:
        self.task_type = task_type
        self.window_minutes = window_minutes
        self.duration_minutes = duration_minutes
        super().__init__(
            f"WINDOW_TOO_SHORT: {task_type.value} requires {duration_minutes} min, "
            f"but the requested window is only {window_minutes} min"
        )


class TaskIntent(BaseModel):
    """Structured task intent produced by a parser or LLM before date expansion."""

    type: TaskType
    details: str = ""
    days: list[str] = Field(min_length=1)
    time_word: TimeWord | None = None
    start_time: time | None = None
    end_time: time | None = None
    people_count: int | None = Field(default=None, gt=0)
    duration_override: int | None = Field(default=None, gt=0)

    @field_validator("days")
    @classmethod
    def _validate_days(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in values:
            token = " ".join(raw.strip().lower().split())
            if token not in _DAY_TOKEN_MAP:
                raise ValueError(f"Unknown day specifier: {raw!r}")
            normalized.append(token)
        return normalized

    @model_validator(mode="after")
    def _validate_time_spec(self) -> TaskIntent:
        has_word = self.time_word is not None
        has_start = self.start_time is not None
        has_end = self.end_time is not None
        if has_start != has_end:
            raise ValueError("Both start_time and end_time must be provided together")
        has_explicit = has_start and has_end
        if not has_word and not has_explicit:
            raise ValueError("Provide either time_word or explicit start_time and end_time")
        if has_word and has_explicit:
            raise ValueError("Provide either time_word or explicit start_time/end_time, not both")
        if (
            has_explicit
            and self.start_time is not None
            and self.end_time is not None
            and self.end_time <= self.start_time
        ):
            raise ValueError("end_time must be after start_time")
        return self


def _resolve_day_offsets(days: list[str]) -> list[int]:
    offsets: set[int] = set()
    for token in days:
        offsets.update(_DAY_TOKEN_MAP[token])
    return sorted(offsets)


def _format_recurrence_label(day_offsets: list[int]) -> str | None:
    if len(day_offsets) <= 1:
        return None
    if day_offsets == [0, 1, 2, 3, 4]:
        return "Mon-Fri"
    if day_offsets == [5, 6]:
        return "Sat-Sun"
    if day_offsets == [0, 1, 2, 3, 4, 5, 6]:
        return "Daily"
    return ",".join(_SHORT_DAY_NAMES[d] for d in day_offsets)


def expand_intent(
    intent: TaskIntent,
    week_start: date,
    catalog: TaskCatalog,
    *,
    household_id: str = "HH1",
    source_request_id: str = "REQ_1",
    task_id_prefix: str = "T",
) -> list[Task]:
    """Expand a TaskIntent into dated Task instances within the single planning week.

    Args:
        intent: Structured intent with day specifiers and time_word or explicit times.
        week_start: Monday starting the 7-day planning horizon (Mon 00:00..Sun 23:59 IST).
        catalog: Task catalog used to resolve duration and required skills.
        household_id: Target household identifier for generated tasks.
        source_request_id: Request identifier attached to generated tasks.
        task_id_prefix: Prefix for deterministic task IDs.

    Raises:
        ValueError: If week_start is not a Monday.
        WindowTooShortError: If the time window is shorter than the resolved duration.
    """
    if week_start.weekday() != 0:
        raise ValueError(f"week_start must be a Monday, got {week_start.isoformat()}")

    spec = catalog.resolve(
        intent.type,
        details=intent.details,
        people_count=intent.people_count,
    )
    duration_min = (
        intent.duration_override if intent.duration_override is not None else spec.duration_min
    )

    if intent.time_word is not None:
        win_start_t, win_end_t = TIME_WORD_BOUNDS[intent.time_word]
    else:
        assert intent.start_time is not None and intent.end_time is not None
        win_start_t, win_end_t = intent.start_time, intent.end_time

    sample_start = datetime.combine(week_start, win_start_t, tzinfo=IST)
    sample_end = datetime.combine(week_start, win_end_t, tzinfo=IST)
    window_delta = sample_end - sample_start
    if window_delta < timedelta(minutes=duration_min):
        raise WindowTooShortError(
            task_type=intent.type,
            window_minutes=int(window_delta.total_seconds() // 60),
            duration_minutes=duration_min,
        )

    day_offsets = _resolve_day_offsets(intent.days)
    recurrence_label = _format_recurrence_label(day_offsets)

    tasks: list[Task] = []
    for idx, offset in enumerate(day_offsets, start=1):
        task_day = week_start + timedelta(days=offset)
        window_start = datetime.combine(task_day, win_start_t, tzinfo=IST)
        window_end = datetime.combine(task_day, win_end_t, tzinfo=IST)
        task_id = f"{task_id_prefix}_{idx}" if len(day_offsets) > 1 else task_id_prefix
        tasks.append(
            Task(
                id=task_id,
                household_id=household_id,
                type=intent.type,
                details=intent.details,
                duration_min=duration_min,
                required_skills=set(spec.required_skills),
                window_start=window_start,
                window_end=window_end,
                people_count=intent.people_count,
                source_request_id=source_request_id,
                recurrence_label=recurrence_label,
            )
        )
    return tasks


_WEEKDAY_TOKEN_OFFSET: dict[RelativeDayToken, int] = {
    RelativeDayToken.MONDAY: 0,
    RelativeDayToken.TUESDAY: 1,
    RelativeDayToken.WEDNESDAY: 2,
    RelativeDayToken.THURSDAY: 3,
    RelativeDayToken.FRIDAY: 4,
    RelativeDayToken.SATURDAY: 5,
    RelativeDayToken.SUNDAY: 6,
}


def _resolve_relative_day(token: RelativeDayToken, ref_date: date) -> date:
    if token == RelativeDayToken.TODAY:
        return ref_date
    if token == RelativeDayToken.TOMORROW:
        return ref_date + timedelta(days=1)
    if token == RelativeDayToken.DAY_AFTER_TOMORROW:
        return ref_date + timedelta(days=2)
    week_start = ref_date - timedelta(days=ref_date.weekday())
    return week_start + timedelta(days=_WEEKDAY_TOKEN_OFFSET[token])


def resolve_disruption_interval(
    reference_time: datetime,
    *,
    start_day: RelativeDayToken = RelativeDayToken.TODAY,
    end_day: RelativeDayToken | None = None,
    time_scope: TimeScope = TimeScope.FULL_DAY,
    start_time: time | None = None,
    end_time: time | None = None,
    clamp_start_to_reference: bool = False,
) -> tuple[datetime, datetime]:
    """Compute timezone-aware Asia/Kolkata (start, end) for a disruption from reference_time.

    All calendar arithmetic is performed here so the LLM never computes dates.
    """
    if reference_time.tzinfo is None or reference_time.utcoffset() is None:
        raise ValueError("reference_time must be timezone-aware")

    ref_ist = reference_time.astimezone(IST)
    ref_date = ref_ist.date()

    d_start = _resolve_relative_day(start_day, ref_date)
    d_end = _resolve_relative_day(end_day, ref_date) if end_day is not None else d_start
    if d_end < d_start:
        raise ValueError(
            f"Disruption end day ({d_end.isoformat()}) cannot be before "
            f"start day ({d_start.isoformat()})"
        )

    if time_scope == TimeScope.FULL_DAY:
        t_start, t_end = time(0, 0), time(23, 59)
    elif time_scope == TimeScope.MORNING:
        t_start, t_end = TIME_WORD_BOUNDS[TimeWord.MORNING]
    elif time_scope == TimeScope.AFTERNOON:
        t_start, t_end = TIME_WORD_BOUNDS[TimeWord.AFTERNOON]
    elif time_scope == TimeScope.EVENING:
        t_start, t_end = TIME_WORD_BOUNDS[TimeWord.EVENING]
    else:
        if start_time is None or end_time is None:
            raise ValueError("Explicit time_scope requires both start_time and end_time")
        t_start, t_end = start_time, end_time

    dt_start = datetime.combine(d_start, t_start, tzinfo=IST)
    dt_end = datetime.combine(d_end, t_end, tzinfo=IST)

    if clamp_start_to_reference and d_start == ref_date and dt_start < ref_ist < dt_end:
        dt_start = ref_ist

    if dt_end <= dt_start:
        raise ValueError(
            f"Disruption end ({dt_end.isoformat()}) must be after start ({dt_start.isoformat()})"
        )
    return dt_start, dt_end
