"""Pydantic v2 request and response models for the HomeOps FastAPI service."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

from homeops.models import (
    AgentResult,
    ApprovalRequest,
    Area,
    Booking,
    BookingStatus,
    Household,
    OutboxMessage,
    Skill,
    TaskType,
)


class CreateRequestBody(BaseModel):
    """Input body for POST /requests."""

    household_id: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=1000)


class RequestAgentResponse(AgentResult):
    """AgentResult returned by POST /requests with optional DEMO_MODE notice."""

    demo_note: str | None = None


class CreateDisruptionBody(BaseModel):
    """Input body for POST /disruptions."""

    text: str = Field(min_length=1, max_length=1000)
    reference_time: datetime | None = None


class DisruptionAgentResponse(AgentResult):
    """AgentResult with before/after diff and zero-churn telemetry for POST /disruptions."""

    affected_booking_ids: list[str] = Field(default_factory=list)
    changed_booking_ids: list[str] = Field(default_factory=list)
    churn: int = Field(default=0, ge=0)
    before_bookings: list[Booking] = Field(default_factory=list)
    after_bookings: list[Booking] = Field(default_factory=list)
    demo_note: str | None = None


class ScheduleBookingItem(BaseModel):
    """Enriched booking entry displayed in the schedule grid."""

    id: str
    task_id: str
    task_type: TaskType | None = None
    details: str = ""
    household_id: str
    household_name: str
    start: datetime
    end: datetime
    status: BookingStatus


class HelperScheduleRow(BaseModel):
    """One helper row in GET /schedule."""

    helper_id: str
    name: str
    skills: list[Skill]
    areas: list[Area]
    daily_cap_minutes: int
    bookings: list[ScheduleBookingItem] = Field(default_factory=list)


class ScheduleResponse(BaseModel):
    """Response model for GET /schedule."""

    week_start: date
    helpers: list[HelperScheduleRow] = Field(default_factory=list)
    households: list[Household] = Field(default_factory=list)


class ApprovalsListResponse(BaseModel):
    """Response model for GET /approvals."""

    approvals: list[ApprovalRequest] = Field(default_factory=list)


class OutboxListResponse(BaseModel):
    """Response model for GET /outbox."""

    messages: list[OutboxMessage] = Field(default_factory=list)


class DemoResetResponse(BaseModel):
    """Response model for POST /demo/reset."""

    ok: bool
    week_start: date
    helpers_count: int
    households_count: int
    bookings_count: int


class HealthResponse(BaseModel):
    """Response model for GET /health."""

    status: str
    mode: Literal["LIVE_MODE", "DEMO_MODE"]
    model: str
    model_reachable: bool
    note: str
