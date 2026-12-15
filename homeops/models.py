"""Pydantic v2 domain models for HomeOps Agent."""

from __future__ import annotations

from datetime import datetime, time
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator


def _ensure_tz_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return dt


AwareDatetime = Annotated[datetime, AfterValidator(_ensure_tz_aware)]


class Skill(StrEnum):
    """Capabilities a helper can have and a task can require."""

    CLEANING = "cleaning"
    DEEP_CLEANING = "deep_cleaning"
    LAUNDRY = "laundry"
    IRONING = "ironing"
    COOKING = "cooking"
    DISHWASHING = "dishwashing"


class Area(StrEnum):
    """Bengaluru service areas."""

    HSR_LAYOUT = "HSR Layout"
    KORAMANGALA = "Koramangala"
    BTM_LAYOUT = "BTM Layout"


class TaskType(StrEnum):
    """Supported household task types."""

    CLEANING = "cleaning"
    DEEP_CLEANING = "deep_cleaning"
    LAUNDRY = "laundry"
    IRONING = "ironing"
    COOKING = "cooking"
    DISHWASHING = "dishwashing"


class BookingStatus(StrEnum):
    """Lifecycle status of a scheduled booking."""

    PLANNED = "planned"
    CANCELLED = "cancelled"
    PENDING_APPROVAL = "pending_approval"


class DisruptionKind(StrEnum):
    """Types of same-day or mid-week schedule disruptions."""

    HELPER_UNAVAILABLE = "helper_unavailable"
    HOUSEHOLD_CANCEL = "household_cancel"
    HELPER_LATE = "helper_late"
    HOUSEHOLD_ADD = "household_add"


class ApprovalStatus(StrEnum):
    """Human approval decision status."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class Language(StrEnum):
    """Supported outbox message languages."""

    EN = "en"
    HINGLISH = "hinglish"


class AgentOutcome(StrEnum):
    """Mandatory three-way outcome for every agent request."""

    ASSIGN = "ASSIGN"
    REFUSE = "REFUSE"
    CLARIFY = "CLARIFY"


class WorkingHours(BaseModel):
    """Daily start and end working hours for a helper."""

    start: time
    end: time

    @model_validator(mode="after")
    def _validate_order(self) -> WorkingHours:
        if self.end <= self.start:
            raise ValueError("working_hours end must be after start")
        return self


class Helper(BaseModel):
    """A household helper with skills, served areas, schedule, and daily cap."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    skills: set[Skill]
    areas: set[Area]
    working_hours: dict[int, WorkingHours]
    daily_cap_minutes: int = Field(gt=0, le=1440)

    @field_validator("working_hours")
    @classmethod
    def _validate_weekdays(cls, value: dict[int, WorkingHours]) -> dict[int, WorkingHours]:
        for day in value:
            if day < 0 or day > 6:
                raise ValueError(f"weekday key must be in 0..6, got {day}")
        return value


class Household(BaseModel):
    """A subscribing household in Bengaluru."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    area: Area
    address_label: str = Field(min_length=1)


class Task(BaseModel):
    """A concrete, dated household task to be scheduled."""

    id: str = Field(min_length=1)
    household_id: str = Field(min_length=1)
    type: TaskType
    details: str = ""
    duration_min: int = Field(gt=0)
    required_skills: set[Skill]
    window_start: AwareDatetime
    window_end: AwareDatetime
    people_count: int | None = Field(default=None, gt=0)
    source_request_id: str = Field(min_length=1)
    recurrence_label: str | None = None

    @model_validator(mode="after")
    def _validate_window(self) -> Task:
        if self.window_end <= self.window_start:
            raise ValueError("window_end must be after window_start")
        return self


class Booking(BaseModel):
    """An assignment of a helper to a task for a specific time interval."""

    id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    helper_id: str = Field(min_length=1)
    start: AwareDatetime
    end: AwareDatetime
    status: BookingStatus = BookingStatus.PLANNED

    @model_validator(mode="after")
    def _validate_interval(self) -> Booking:
        if self.end <= self.start:
            raise ValueError("booking end must be after start")
        return self


class AssignmentHistory(BaseModel):
    """Historical count of completed services between a household and helper."""

    household_id: str = Field(min_length=1)
    helper_id: str = Field(min_length=1)
    times_served: int = Field(ge=0)


class Disruption(BaseModel):
    """An event disrupting the current weekly schedule."""

    id: str = Field(min_length=1)
    kind: DisruptionKind
    helper_id: str | None = None
    household_id: str | None = None
    start: AwareDatetime
    end: AwareDatetime
    raw_text: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_interval(self) -> Disruption:
        if self.end <= self.start:
            raise ValueError("disruption end must be after start")
        return self


class ApprovalRequest(BaseModel):
    """Human-in-the-loop approval request triggered by deterministic gate rules."""

    id: str = Field(min_length=1)
    change_summary: str = Field(min_length=1)
    reasons: list[str]
    status: ApprovalStatus = ApprovalStatus.PENDING
    proposed_bookings: list[Booking] = Field(default_factory=list)


class OutboxMessage(BaseModel):
    """Simulated WhatsApp-style notification stored in the outbox table."""

    id: str = Field(min_length=1)
    household_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    language: Language
    created_at: AwareDatetime
    related_booking_ids: list[str] = Field(default_factory=list)


class AgentResult(BaseModel):
    """Structured output returned by the HomeOps agent for a request."""

    outcome: AgentOutcome
    tasks: list[Task] = Field(default_factory=list)
    bookings: list[Booking] = Field(default_factory=list)
    approvals: list[ApprovalRequest] = Field(default_factory=list)
    messages: list[OutboxMessage] = Field(default_factory=list)
    refusal_reason: str | None = None
    clarifying_question: str | None = None
    trace_id: str = Field(min_length=1)
