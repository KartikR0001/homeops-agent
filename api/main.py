"""FastAPI backend for HomeOps Agent (LIVE_MODE with Ollama or scripted DEMO_MODE)."""

import os
import time as time_mod
from collections import defaultdict, deque
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.demo_client import DEMO_MODE_NOTE, DemoModeUnrecordedError, DemoReplayLLMClient
from api.schemas import (
    ApprovalsListResponse,
    CreateDisruptionBody,
    CreateRequestBody,
    DemoResetResponse,
    DisruptionAgentResponse,
    HealthResponse,
    HelperScheduleRow,
    OutboxListResponse,
    RequestAgentResponse,
    ScheduleBookingItem,
    ScheduleResponse,
)
from homeops.agent.approvals import ApprovalDecision, approve, reject
from homeops.agent.disruption import affected_bookings, handle_disruption
from homeops.agent.pipeline import run_agent
from homeops.constraints import Schedule, WorldState, churn, schedule_diff
from homeops.db import (
    ApprovalRequestRow,
    AssignmentHistoryRow,
    BookingRow,
    HelperRow,
    HouseholdRow,
    OutboxMessageRow,
    TaskRow,
    create_db_engine,
    create_session_factory,
    init_db,
)
from homeops.llm.client import LLMClient, OllamaClient, load_llm_config
from homeops.models import AgentOutcome, Booking, Task
from homeops.seed import seed_world
from homeops.time_rules import IST

DEFAULT_WEEK_START = date(2026, 12, 14)
DEFAULT_TRACES_DIR = Path(__file__).resolve().parent.parent / "traces"


def is_demo_mode() -> bool:
    return os.environ.get("DEMO_MODE", "0").strip() in ("1", "true", "TRUE", "yes")


def _database_url() -> str:
    return os.environ.get("DATABASE_URL", "sqlite:///./homeops.db")


def _cors_origins() -> list[str]:
    raw = os.environ.get("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


class RateLimiter:
    """Simple in-memory sliding-window rate limiter for POST endpoints."""

    def __init__(self, max_per_minute: int = 60) -> None:
        self.max_per_minute = max_per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        self._hits.clear()

    def check(self, request: Request) -> None:
        limit = int(os.environ.get("RATE_LIMIT_PER_MIN", str(self.max_per_minute)))
        if limit <= 0:
            return
        client_ip = request.client.host if request.client else "unknown"
        now = time_mod.monotonic()
        bucket = self._hits[client_ip]
        while bucket and (now - bucket[0]) > 60.0:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Please wait a moment before retrying.",
            )
        bucket.append(now)


rate_limiter = RateLimiter()


def enforce_rate_limit(request: Request) -> None:
    rate_limiter.check(request)


def _load_world_and_schedule(session: Session) -> tuple[WorldState, Schedule]:
    helpers = [r.to_model() for r in session.scalars(select(HelperRow)).all()]
    households = [r.to_model() for r in session.scalars(select(HouseholdRow)).all()]
    history = [r.to_model() for r in session.scalars(select(AssignmentHistoryRow)).all()]
    tasks = [r.to_model() for r in session.scalars(select(TaskRow)).all()]
    bookings = [r.to_model() for r in session.scalars(select(BookingRow)).all()]
    world = WorldState(helpers=helpers, households=households, history=history)
    schedule = Schedule.from_bookings_and_tasks(bookings, tasks)
    return world, schedule


def create_app(
    *,
    database_url: str | None = None,
    llm_client_override: LLMClient | None = None,
    traces_dir: Path = DEFAULT_TRACES_DIR,
) -> FastAPI:
    """Build and configure the HomeOps FastAPI application."""
    db_url = database_url or _database_url()
    connect_args = {"check_same_thread": False} if db_url.startswith("sqlite") else {}
    engine = create_db_engine(db_url)
    if connect_args:
        from sqlalchemy import create_engine

        engine = create_engine(db_url, future=True, connect_args=connect_args)
    session_factory = create_session_factory(engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        init_db(engine)
        with session_factory() as s:
            if not s.scalars(select(HelperRow).limit(1)).first():
                seed_world(s, week_start=DEFAULT_WEEK_START, seed=42)
        yield

    app = FastAPI(
        title="HomeOps Agent API",
        version="0.1.0",
        description=(
            "AI dispatcher for household help in Bengaluru. "
            "Runs locally on Qwen3 8B (LIVE_MODE) or as a scripted demo with no model (DEMO_MODE)."
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins(),
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )

    def get_db() -> Iterator[Session]:
        with session_factory() as session:
            yield session

    def get_llm_client() -> Iterator[LLMClient]:
        if llm_client_override is not None:
            yield llm_client_override
            return
        if is_demo_mode():
            yield DemoReplayLLMClient()
            return
        client = OllamaClient()
        try:
            yield client
        finally:
            client.close()

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    def get_health() -> HealthResponse:
        cfg = load_llm_config()
        mode: Literal["LIVE_MODE", "DEMO_MODE"] = "DEMO_MODE" if is_demo_mode() else "LIVE_MODE"
        if mode == "DEMO_MODE":
            return HealthResponse(
                status="ok",
                mode=mode,
                model=cfg.model,
                model_reachable=False,
                note=DEMO_MODE_NOTE,
            )

        reachable = False
        try:
            resp = httpx.get(f"{cfg.base_url.rstrip('/')}/api/tags", timeout=2.0)
            reachable = resp.status_code == 200
        except Exception:
            reachable = False
        return HealthResponse(
            status="ok",
            mode=mode,
            model=cfg.model,
            model_reachable=reachable,
            note="Running locally on Qwen3 8B via Ollama"
            if reachable
            else f"Ollama not reachable at {cfg.base_url}",
        )

    @app.get("/schedule", response_model=ScheduleResponse, tags=["schedule"])
    def get_schedule(
        session: Annotated[Session, Depends(get_db)],
        week_start: Annotated[date, Query()] = DEFAULT_WEEK_START,
    ) -> ScheduleResponse:
        world, schedule = _load_world_and_schedule(session)
        hh_map = world.household_map()
        by_helper: dict[str, list[ScheduleBookingItem]] = {h.id: [] for h in world.helpers}

        for entry in schedule.entries:
            b = entry.booking
            t = entry.resolved_task()
            hh_id = t.household_id if t is not None else "HH1"
            hh = hh_map.get(hh_id)
            item = ScheduleBookingItem(
                id=b.id,
                task_id=b.task_id,
                task_type=t.type if t is not None else None,
                details=t.details if t is not None else "",
                household_id=hh_id,
                household_name=hh.name if hh is not None else hh_id,
                start=b.start,
                end=b.end,
                status=b.status,
            )
            by_helper.setdefault(b.helper_id, []).append(item)

        rows = [
            HelperScheduleRow(
                helper_id=h.id,
                name=h.name,
                skills=sorted(h.skills),
                areas=sorted(h.areas),
                daily_cap_minutes=h.daily_cap_minutes,
                bookings=sorted(by_helper.get(h.id, []), key=lambda x: (x.start, x.id)),
            )
            for h in world.helpers
        ]
        return ScheduleResponse(
            week_start=week_start,
            helpers=rows,
            households=world.households,
        )

    @app.post(
        "/requests",
        response_model=RequestAgentResponse,
        dependencies=[Depends(enforce_rate_limit)],
        tags=["requests"],
    )
    def post_requests(
        body: CreateRequestBody,
        session: Annotated[Session, Depends(get_db)],
        client: Annotated[LLMClient, Depends(get_llm_client)],
    ) -> RequestAgentResponse:
        world, existing_schedule = _load_world_and_schedule(session)
        if body.household_id not in world.household_map():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unknown household_id: {body.household_id}",
            )

        try:
            res = run_agent(
                body.text,
                world,
                DEFAULT_WEEK_START,
                client,
                use_validator=True,
                household_id=body.household_id,
                existing_schedule=existing_schedule,
                session=session,
                traces_dir=traces_dir,
            )
        except DemoModeUnrecordedError:
            return RequestAgentResponse(
                outcome=AgentOutcome.REFUSE,
                refusal_reason=f"DEMO_MODE: {DEMO_MODE_NOTE}",
                trace_id="demo_unrecorded",
                demo_note=DEMO_MODE_NOTE,
            )

        return RequestAgentResponse(
            **res.model_dump(),
            demo_note=DEMO_MODE_NOTE if is_demo_mode() else None,
        )

    @app.post(
        "/disruptions",
        response_model=DisruptionAgentResponse,
        dependencies=[Depends(enforce_rate_limit)],
        tags=["disruptions"],
    )
    def post_disruptions(
        body: CreateDisruptionBody,
        session: Annotated[Session, Depends(get_db)],
        client: Annotated[LLMClient, Depends(get_llm_client)],
    ) -> DisruptionAgentResponse:
        world, before_schedule = _load_world_and_schedule(session)
        ref_time = body.reference_time or datetime(2026, 12, 14, 7, 0, tzinfo=IST)
        if ref_time.tzinfo is None or ref_time.utcoffset() is None:
            ref_time = ref_time.replace(tzinfo=IST)

        try:
            parsed, dis_res = handle_disruption(
                body.text,
                world,
                before_schedule,
                ref_time,
                client,
                session=session,
                traces_dir=traces_dir,
            )
        except DemoModeUnrecordedError:
            return DisruptionAgentResponse(
                outcome=AgentOutcome.REFUSE,
                refusal_reason=f"DEMO_MODE: {DEMO_MODE_NOTE}",
                trace_id="demo_unrecorded",
                before_bookings=[e.booking for e in before_schedule.entries],
                after_bookings=[e.booking for e in before_schedule.entries],
                demo_note=DEMO_MODE_NOTE,
            )

        before_bookings = [e.booking for e in before_schedule.entries]
        if parsed.disruption is None or dis_res.outcome != AgentOutcome.ASSIGN:
            return DisruptionAgentResponse(
                **dis_res.model_dump(),
                before_bookings=before_bookings,
                after_bookings=before_bookings,
                demo_note=DEMO_MODE_NOTE if is_demo_mode() else None,
            )

        aff_ids = sorted(affected_bookings(parsed.disruption, before_schedule))
        after_tasks: list[Task] = list(dis_res.tasks)
        after_bookings: list[Booking] = list(dis_res.bookings)
        after_schedule = Schedule.from_bookings_and_tasks(after_bookings, after_tasks)
        diff = schedule_diff(before_schedule, after_schedule)
        changed_ids = sorted(
            {
                *[c.booking_id for c in diff.changed],
                *[a.booking.id for a in diff.added],
                *[r.booking.id for r in diff.removed],
            }
        )
        churn_val = churn(before_schedule, after_schedule, set(aff_ids))

        return DisruptionAgentResponse(
            **dis_res.model_dump(),
            affected_booking_ids=aff_ids,
            changed_booking_ids=changed_ids,
            churn=churn_val,
            before_bookings=before_bookings,
            after_bookings=after_bookings,
            demo_note=DEMO_MODE_NOTE if is_demo_mode() else None,
        )

    @app.get("/approvals", response_model=ApprovalsListResponse, tags=["approvals"])
    def get_approvals(
        session: Annotated[Session, Depends(get_db)],
    ) -> ApprovalsListResponse:
        rows = session.scalars(select(ApprovalRequestRow)).all()
        return ApprovalsListResponse(approvals=[r.to_model() for r in rows])

    @app.post(
        "/approvals/{request_id}/approve",
        response_model=ApprovalDecision,
        dependencies=[Depends(enforce_rate_limit)],
        tags=["approvals"],
    )
    def post_approve(
        request_id: str, session: Annotated[Session, Depends(get_db)]
    ) -> ApprovalDecision:
        try:
            return approve(session, request_id)
        except ValueError as exc:
            msg = str(exc)
            code = status.HTTP_404_NOT_FOUND if "not found" in msg else status.HTTP_409_CONFLICT
            raise HTTPException(status_code=code, detail=msg) from exc

    @app.post(
        "/approvals/{request_id}/reject",
        response_model=ApprovalDecision,
        dependencies=[Depends(enforce_rate_limit)],
        tags=["approvals"],
    )
    def post_reject(
        request_id: str, session: Annotated[Session, Depends(get_db)]
    ) -> ApprovalDecision:
        try:
            return reject(session, request_id)
        except ValueError as exc:
            msg = str(exc)
            code = status.HTTP_404_NOT_FOUND if "not found" in msg else status.HTTP_409_CONFLICT
            raise HTTPException(status_code=code, detail=msg) from exc

    @app.get("/outbox", response_model=OutboxListResponse, tags=["outbox"])
    def get_outbox(
        session: Annotated[Session, Depends(get_db)],
        household_id: Annotated[str | None, Query()] = None,
    ) -> OutboxListResponse:
        stmt = select(OutboxMessageRow)
        if household_id:
            stmt = stmt.where(OutboxMessageRow.household_id == household_id)
        rows = session.scalars(stmt).all()
        msgs = sorted(
            [r.to_model() for r in rows], key=lambda m: (m.created_at, m.id), reverse=True
        )
        return OutboxListResponse(messages=msgs)

    @app.post(
        "/demo/reset",
        response_model=DemoResetResponse,
        dependencies=[Depends(enforce_rate_limit)],
        tags=["demo"],
    )
    def post_demo_reset(session: Annotated[Session, Depends(get_db)]) -> DemoResetResponse:
        if not is_demo_mode():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="POST /demo/reset is disabled unless DEMO_MODE=1",
            )
        seeded = seed_world(session, week_start=DEFAULT_WEEK_START, seed=42)
        return DemoResetResponse(
            ok=True,
            week_start=seeded.week_start,
            helpers_count=len(seeded.helpers),
            households_count=len(seeded.households),
            bookings_count=len(seeded.bookings),
        )

    return app


app = create_app()
