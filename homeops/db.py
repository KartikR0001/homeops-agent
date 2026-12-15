"""SQLAlchemy 2.0 ORM models and database helpers."""

from __future__ import annotations

from datetime import UTC, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import (
    JSON,
    DateTime,
    Engine,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from homeops.models import (
    AgentOutcome,
    AgentResult,
    ApprovalRequest,
    ApprovalStatus,
    Area,
    AssignmentHistory,
    Booking,
    BookingStatus,
    Disruption,
    DisruptionKind,
    Helper,
    Household,
    Language,
    OutboxMessage,
    Skill,
    Task,
    TaskType,
    WorkingHours,
)

IST = ZoneInfo("Asia/Kolkata")


class TZDateTime(TypeDecorator[datetime]):
    """Store datetimes as UTC in SQLite/Postgres and restore as Asia/Kolkata."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Cannot persist naive datetime")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(IST)


class Base(DeclarativeBase):
    """Declarative base for HomeOps SQLAlchemy models."""


class HelperRow(Base):
    __tablename__ = "helpers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    skills: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    areas: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    working_hours: Mapped[dict[str, dict[str, str]]] = mapped_column(JSON, nullable=False)
    daily_cap_minutes: Mapped[int] = mapped_column(Integer, nullable=False)

    @classmethod
    def from_model(cls, helper: Helper) -> HelperRow:
        return cls(
            id=helper.id,
            name=helper.name,
            skills=sorted(s.value for s in helper.skills),
            areas=sorted(a.value for a in helper.areas),
            working_hours={
                str(day): {"start": wh.start.isoformat(), "end": wh.end.isoformat()}
                for day, wh in sorted(helper.working_hours.items())
            },
            daily_cap_minutes=helper.daily_cap_minutes,
        )

    def to_model(self) -> Helper:
        return Helper(
            id=self.id,
            name=self.name,
            skills={Skill(s) for s in self.skills},
            areas={Area(a) for a in self.areas},
            working_hours={
                int(day): WorkingHours(
                    start=time.fromisoformat(bounds["start"]),
                    end=time.fromisoformat(bounds["end"]),
                )
                for day, bounds in self.working_hours.items()
            },
            daily_cap_minutes=self.daily_cap_minutes,
        )


class HouseholdRow(Base):
    __tablename__ = "households"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    area: Mapped[str] = mapped_column(String(64), nullable=False)
    address_label: Mapped[str] = mapped_column(String(256), nullable=False)

    @classmethod
    def from_model(cls, household: Household) -> HouseholdRow:
        return cls(
            id=household.id,
            name=household.name,
            area=household.area.value,
            address_label=household.address_label,
        )

    def to_model(self) -> Household:
        return Household(
            id=self.id,
            name=self.name,
            area=Area(self.area),
            address_label=self.address_label,
        )


class TaskRow(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    household_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("households.id"), nullable=False
    )
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    details: Mapped[str] = mapped_column(Text, nullable=False, default="")
    duration_min: Mapped[int] = mapped_column(Integer, nullable=False)
    required_skills: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    window_start: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    window_end: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    people_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    recurrence_label: Mapped[str | None] = mapped_column(String(64), nullable=True)

    @classmethod
    def from_model(cls, task: Task) -> TaskRow:
        return cls(
            id=task.id,
            household_id=task.household_id,
            type=task.type.value,
            details=task.details,
            duration_min=task.duration_min,
            required_skills=sorted(s.value for s in task.required_skills),
            window_start=task.window_start,
            window_end=task.window_end,
            people_count=task.people_count,
            source_request_id=task.source_request_id,
            recurrence_label=task.recurrence_label,
        )

    def to_model(self) -> Task:
        return Task(
            id=self.id,
            household_id=self.household_id,
            type=TaskType(self.type),
            details=self.details,
            duration_min=self.duration_min,
            required_skills={Skill(s) for s in self.required_skills},
            window_start=self.window_start,
            window_end=self.window_end,
            people_count=self.people_count,
            source_request_id=self.source_request_id,
            recurrence_label=self.recurrence_label,
        )


class BookingRow(Base):
    __tablename__ = "bookings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), nullable=False)
    helper_id: Mapped[str] = mapped_column(String(64), ForeignKey("helpers.id"), nullable=False)
    start: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    end: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)

    @classmethod
    def from_model(cls, booking: Booking) -> BookingRow:
        return cls(
            id=booking.id,
            task_id=booking.task_id,
            helper_id=booking.helper_id,
            start=booking.start,
            end=booking.end,
            status=booking.status.value,
        )

    def to_model(self) -> Booking:
        return Booking(
            id=self.id,
            task_id=self.task_id,
            helper_id=self.helper_id,
            start=self.start,
            end=self.end,
            status=BookingStatus(self.status),
        )


class AssignmentHistoryRow(Base):
    __tablename__ = "assignment_history"

    household_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("households.id"), primary_key=True
    )
    helper_id: Mapped[str] = mapped_column(String(64), ForeignKey("helpers.id"), primary_key=True)
    times_served: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    @classmethod
    def from_model(cls, hist: AssignmentHistory) -> AssignmentHistoryRow:
        return cls(
            household_id=hist.household_id,
            helper_id=hist.helper_id,
            times_served=hist.times_served,
        )

    def to_model(self) -> AssignmentHistory:
        return AssignmentHistory(
            household_id=self.household_id,
            helper_id=self.helper_id,
            times_served=self.times_served,
        )


class DisruptionRow(Base):
    __tablename__ = "disruptions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    helper_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("helpers.id"), nullable=True
    )
    household_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("households.id"), nullable=True
    )
    start: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    end: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    @classmethod
    def from_model(
        cls,
        disruption: Disruption,
        *,
        idempotency_hash: str | None = None,
    ) -> DisruptionRow:
        return cls(
            id=disruption.id,
            kind=disruption.kind.value,
            helper_id=disruption.helper_id,
            household_id=disruption.household_id,
            start=disruption.start,
            end=disruption.end,
            raw_text=disruption.raw_text,
            idempotency_hash=idempotency_hash,
        )

    def to_model(self) -> Disruption:
        return Disruption(
            id=self.id,
            kind=DisruptionKind(self.kind),
            helper_id=self.helper_id,
            household_id=self.household_id,
            start=self.start,
            end=self.end,
            raw_text=self.raw_text,
        )


class ApprovalRequestRow(Base):
    __tablename__ = "approval_requests"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    change_summary: Mapped[str] = mapped_column(Text, nullable=False)
    reasons: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    proposed_bookings: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)

    @classmethod
    def from_model(cls, approval: ApprovalRequest) -> ApprovalRequestRow:
        return cls(
            id=approval.id,
            change_summary=approval.change_summary,
            reasons=list(approval.reasons),
            status=approval.status.value,
            proposed_bookings=[b.model_dump(mode="json") for b in approval.proposed_bookings],
        )

    def to_model(self) -> ApprovalRequest:
        return ApprovalRequest(
            id=self.id,
            change_summary=self.change_summary,
            reasons=list(self.reasons),
            status=ApprovalStatus(self.status),
            proposed_bookings=[Booking.model_validate(b) for b in self.proposed_bookings],
        )


class OutboxMessageRow(Base):
    __tablename__ = "outbox"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    household_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("households.id"), nullable=False
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    related_booking_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False)

    @classmethod
    def from_model(cls, msg: OutboxMessage) -> OutboxMessageRow:
        return cls(
            id=msg.id,
            household_id=msg.household_id,
            text=msg.text,
            language=msg.language.value,
            created_at=msg.created_at,
            related_booking_ids=list(msg.related_booking_ids),
        )

    def to_model(self) -> OutboxMessage:
        return OutboxMessage(
            id=self.id,
            household_id=self.household_id,
            text=self.text,
            language=Language(self.language),
            created_at=self.created_at,
            related_booking_ids=list(self.related_booking_ids),
        )


class AgentResultRow(Base):
    __tablename__ = "agent_results"

    trace_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    tasks: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    bookings: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    approvals: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    messages: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    refusal_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    clarifying_question: Mapped[str | None] = mapped_column(Text, nullable=True)

    @classmethod
    def from_model(cls, result: AgentResult) -> AgentResultRow:
        return cls(
            trace_id=result.trace_id,
            outcome=result.outcome.value,
            tasks=[t.model_dump(mode="json") for t in result.tasks],
            bookings=[b.model_dump(mode="json") for b in result.bookings],
            approvals=[a.model_dump(mode="json") for a in result.approvals],
            messages=[m.model_dump(mode="json") for m in result.messages],
            refusal_reason=result.refusal_reason,
            clarifying_question=result.clarifying_question,
        )

    def to_model(self) -> AgentResult:
        return AgentResult(
            outcome=AgentOutcome(self.outcome),
            tasks=[Task.model_validate(t) for t in self.tasks],
            bookings=[Booking.model_validate(b) for b in self.bookings],
            approvals=[ApprovalRequest.model_validate(a) for a in self.approvals],
            messages=[OutboxMessage.model_validate(m) for m in self.messages],
            refusal_reason=self.refusal_reason,
            clarifying_question=self.clarifying_question,
            trace_id=self.trace_id,
        )


def create_db_engine(database_url: str = "sqlite:///./homeops.db") -> Engine:
    """Create a SQLAlchemy engine for the given database URL."""
    return create_engine(database_url, future=True)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a SQLAlchemy session factory bound to the given engine."""
    return sessionmaker(bind=engine, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    """Create all tables if they do not exist."""
    Base.metadata.create_all(engine)
