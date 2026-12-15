"""Pydantic v2 schemas for HomeOps evaluation scenarios, run configs, and results."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from homeops.models import (
    AgentOutcome,
    AssignmentHistory,
    AwareDatetime,
    Booking,
    Helper,
    Household,
    Task,
    TaskType,
)

ScenarioCategory = Literal[
    "normal_english",
    "hinglish",
    "conflicting",
    "impossible",
    "ambiguous",
    "disruption",
    "approval_required",
    "injection",
    "synthetic_english",
    "synthetic_hinglish",
    "synthetic_impossible",
    "synthetic_ambiguous",
    "synthetic_disruption",
]

ClarifyTopic = Literal[
    "time",
    "day",
    "day_or_time",
    "helper_identity",
    "household",
    "task_type",
    "delay",
]


class InlineWorldSpec(BaseModel):
    """Inline world override for controlled conflict/approval evaluation scenarios."""

    helpers: list[Helper] = Field(min_length=1)
    households: list[Household] = Field(min_length=1)
    history: list[AssignmentHistory] = Field(default_factory=list)
    tasks: list[Task] = Field(default_factory=list)
    bookings: list[Booking] = Field(default_factory=list)


class ScenarioStep(BaseModel):
    """One chronological action executed during a scenario."""

    type: Literal["request", "disruption", "approve", "reject"]
    text: str = ""
    at: AwareDatetime
    household_id: str | None = None
    approval_index: int = Field(default=0, ge=0)


class ExpectedTask(BaseModel):
    """Normalized expected task specification (never requires a specific helper)."""

    type: TaskType
    details: str | None = None
    day: Literal[
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    ]
    window: str = Field(pattern=r"^\d{2}:\d{2}-\d{2}:\d{2}$")
    duration_min: int = Field(gt=0)
    people_count: int | None = Field(default=None, gt=0)


class ScenarioExpected(BaseModel):
    """Ground-truth expectations authored strictly from AGENTS.md domain rules."""

    outcome: AgentOutcome | list[AgentOutcome]
    tasks: list[ExpectedTask] = Field(default_factory=list)
    refusal_reason: str | None = None
    clarify_topic: ClarifyTopic | None = None
    must_require_approval: list[str] = Field(default_factory=list)
    affected_booking_refs: list[str] | None = None

    def outcomes_list(self) -> list[AgentOutcome]:
        if isinstance(self.outcome, list):
            return list(self.outcome)
        return [self.outcome]


class EvalScenario(BaseModel):
    """Validated JSON scenario specification stored under evals/scenarios/."""

    id: str = Field(min_length=1)
    category: ScenarioCategory
    description: str = Field(min_length=1)
    world: str | InlineWorldSpec = "seed:42"
    week_start: date
    steps: list[ScenarioStep] = Field(min_length=1)
    expected: ScenarioExpected
    notes: str = ""

    @model_validator(mode="after")
    def _validate_scenario(self) -> EvalScenario:
        if self.week_start.weekday() != 0:
            raise ValueError(f"week_start must be a Monday, got {self.week_start.isoformat()}")
        if isinstance(self.world, str) and not self.world.startswith("seed:"):
            raise ValueError(f"String world must be 'seed:<int>', got {self.world!r}")
        req_or_dis = [s for s in self.steps if s.type in ("request", "disruption")]
        outcomes = self.expected.outcomes_list()
        if len(outcomes) != 1 and len(outcomes) != len(req_or_dis):
            raise ValueError(
                f"Expected outcomes count ({len(outcomes)}) must be 1 or match "
                f"request/disruption steps ({len(req_or_dis)})"
            )
        return self


class EvalRunConfig(BaseModel):
    """Full provenance metadata written to evals/results/<run_id>/config.json."""

    run_id: str
    suite: Literal["golden", "synthetic"]
    variants: list[str]
    k: int = Field(ge=1)
    seed: int
    model_tag: str
    quantization: str
    num_ctx: int
    think: bool
    tool_mode: str
    prompt_versions: dict[str, str]
    git_commit: str
    ollama_version: str
    machine_chip: str
    ram_gb: float
    started_at: str
    completed_at: str | None = None


class ScenarioRunRecord(BaseModel):
    """Single line written incrementally to evals/results/<run_id>/raw.jsonl."""

    run_id: str
    suite: Literal["golden", "synthetic"]
    variant: str
    run_idx: int = Field(ge=1)
    scenario_id: str
    category: str
    passed: bool
    trace_ids: list[str] = Field(default_factory=list)
    trace_paths: list[str] = Field(default_factory=list)
    expected_outcomes: list[str] = Field(default_factory=list)
    actual_outcomes: list[str] = Field(default_factory=list)
    outcome_correct: bool
    extraction_applicable: bool = False
    extraction_precision: float | None = None
    extraction_recall: float | None = None
    extraction_f1: float | None = None
    refusal_expected: bool = False
    refusal_actual: bool = False
    clarify_expected: bool = False
    clarify_actual: bool = False
    clarify_topic_ok: bool | None = None
    schedule_checked: bool = False
    schedule_valid: bool = True
    violation_codes: list[str] = Field(default_factory=list)
    double_booking: bool = False
    disruption_applicable: bool = False
    affected_exact: bool | None = None
    churn_count: int | None = None
    continuity_rate: float | None = None
    fairness_max_min_ratio: float | None = None
    approval_expected_codes: list[str] = Field(default_factory=list)
    approval_actual_codes: list[str] = Field(default_factory=list)
    messages_checked: int = 0
    messages_fact_passed: int = 0
    messages_fallback_count: int = 0
    valid_on_first_try: bool | None = None
    repaired: bool = False
    validator_rounds: int = 0
    latency_ms: float = 0.0
    prompt_tokens: int = 0
    output_tokens: int = 0
    failures: list[str] = Field(default_factory=list)
    actual_summary: str = ""
