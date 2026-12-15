"""Request understanding with deterministic pre/post-processing and repair retries.

Built for a small local model (Qwen3 8B):
- Pre-processing normalizes Hinglish via data/glossary.yaml and resolves relative days.
- One JSON-schema constrained structured LLM call returns a discriminated union on `action`.
- Post-processing validates via expand_intent(), deduplicates, runs an invention check,
  and repairs invalid output once before refusing with MODEL_OUTPUT_INVALID.
"""

from __future__ import annotations

import re
from datetime import date, time, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Field, RootModel, ValidationError, model_validator

from homeops.catalog import TaskCatalog, load_catalog
from homeops.constraints import WorldState
from homeops.llm.client import (
    CallStats,
    LLMClient,
    StructuredOutputError,
    load_llm_config,
)
from homeops.models import AgentOutcome, Task, TaskType
from homeops.time_rules import TaskIntent, TimeWord, WindowTooShortError, expand_intent

DEFAULT_GLOSSARY_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "glossary.yaml"
DEFAULT_PROMPT_PATH = Path(__file__).resolve().parent.parent.parent / "prompts" / "understand_v1.md"
PLAIN_PROMPT_PATH = (
    Path(__file__).resolve().parent.parent.parent / "prompts" / "understand_plain.md"
)

_WEEKDAY_NAMES: tuple[str, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


class DayToken(StrEnum):
    """Allowed day tokens emitted by the LLM (never calendar dates)."""

    MONDAY = "monday"
    TUESDAY = "tuesday"
    WEDNESDAY = "wednesday"
    THURSDAY = "thursday"
    FRIDAY = "friday"
    SATURDAY = "saturday"
    SUNDAY = "sunday"
    WEEKDAYS = "weekdays"
    WEEKEND = "weekend"
    DAILY = "daily"


class MissingField(StrEnum):
    """Fields that may be missing when asking for clarification."""

    TASK_TYPE = "task_type"
    DAYS = "days"
    TIME = "time"
    PEOPLE_COUNT = "people_count"
    DETAILS = "details"
    CONFIRMATION = "confirmation"


class RefusalCode(StrEnum):
    """Structured refusal codes for request understanding."""

    UNSUPPORTED_TASK = "UNSUPPORTED_TASK"
    AREA_NOT_SERVED = "AREA_NOT_SERVED"
    IMPOSSIBLE_TIME = "IMPOSSIBLE_TIME"
    OUT_OF_HORIZON = "OUT_OF_HORIZON"
    MODEL_OUTPUT_INVALID = "MODEL_OUTPUT_INVALID"
    OTHER = "OTHER"


class GlossaryRule(BaseModel):
    pattern: str
    replacement: str


class Glossary(BaseModel):
    """Hinglish normalization rules and task-evidence keywords."""

    replacements: list[GlossaryRule] = Field(default_factory=list)
    task_evidence_keywords: dict[TaskType, list[str]] = Field(default_factory=dict)


def load_glossary(path: Path = DEFAULT_GLOSSARY_PATH) -> Glossary:
    """Load glossary normalization rules and evidence keywords from YAML."""
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    return Glossary.model_validate(raw)


def load_prompt(path: Path = DEFAULT_PROMPT_PATH) -> str:
    """Load a system prompt from disk."""
    return path.read_text(encoding="utf-8").strip()


def normalize_request_text(
    text: str,
    reference_date: date,
    glossary: Glossary | None = None,
) -> str:
    """Apply Hinglish glossary replacements and resolve relative day words deterministically."""
    active_glossary = glossary if glossary is not None else load_glossary()
    normalized = text
    for rule in active_glossary.replacements:
        normalized = re.sub(rule.pattern, rule.replacement, normalized, flags=re.IGNORECASE)

    # Deterministically resolve relative day words using reference_date.
    today_name = _WEEKDAY_NAMES[reference_date.weekday()]
    tomorrow_date = reference_date + timedelta(days=1)
    day_after_date = reference_date + timedelta(days=2)
    week_end_date = reference_date + timedelta(days=6 - reference_date.weekday())

    normalized = re.sub(
        r"\bday\s+after\s+tomorrow\b",
        _WEEKDAY_NAMES[day_after_date.weekday()],
        normalized,
        flags=re.I,
    )
    if tomorrow_date <= week_end_date:
        normalized = re.sub(
            r"\btomorrow\b",
            _WEEKDAY_NAMES[tomorrow_date.weekday()],
            normalized,
            flags=re.IGNORECASE,
        )
    normalized = re.sub(r"\btoday\b", today_name, normalized, flags=re.IGNORECASE)
    return " ".join(normalized.split())


def _parse_hhmm(raw: str) -> time:
    cleaned = raw.strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", cleaned)
    if not match:
        raise ValueError(f"Time must be HH:MM 24-hour format, got {raw!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid 24-hour time {raw!r}")
    return time(hour, minute)


class LLMTaskIntent(BaseModel):
    """Flat, enum-constrained task intent schema emitted by the LLM (no calendar dates)."""

    type: TaskType
    details: str = ""
    days: list[DayToken] = Field(min_length=1)
    time_word: TimeWord | None = None
    start_time: str | None = None
    end_time: str | None = None
    people_count: int | None = Field(
        default=None,
        gt=0,
        description="Number of people ONLY if explicitly mentioned; otherwise null.",
    )
    duration_override: int | None = Field(
        default=None,
        gt=0,
        description="Explicit duration in minutes ONLY if user states hours/minutes; else null.",
    )

    @model_validator(mode="after")
    def _validate_times(self) -> LLMTaskIntent:
        has_word = self.time_word is not None
        has_start = self.start_time is not None and self.start_time.strip() != ""
        has_end = self.end_time is not None and self.end_time.strip() != ""
        if not has_start:
            self.start_time = None
        if not has_end:
            self.end_time = None
        if has_start != has_end:
            raise ValueError("Both start_time and end_time must be set together")
        has_explicit = has_start and has_end
        if has_word and has_explicit:
            # Prefer explicit times if model emitted both, or reject cleanly.
            raise ValueError("Provide either time_word or start_time/end_time, not both")
        if not has_word and not has_explicit:
            raise ValueError("Provide either time_word or explicit start_time and end_time")
        if has_explicit and self.start_time is not None and self.end_time is not None:
            st = _parse_hhmm(self.start_time)
            et = _parse_hhmm(self.end_time)
            if et <= st:
                raise ValueError("end_time must be after start_time")
        return self

    def to_task_intent(self) -> TaskIntent:
        return TaskIntent(
            type=self.type,
            details=self.details.strip(),
            days=[d.value for d in self.days],
            time_word=self.time_word,
            start_time=_parse_hhmm(self.start_time) if self.start_time is not None else None,
            end_time=_parse_hhmm(self.end_time) if self.end_time is not None else None,
            people_count=self.people_count,
            duration_override=self.duration_override,
        )


class SubmitIntentsAction(BaseModel):
    action: Literal["submit_intents"]
    intents: list[LLMTaskIntent] = Field(min_length=1)


class AskClarificationAction(BaseModel):
    action: Literal["ask_clarification"]
    question: str = Field(min_length=1)
    missing: list[MissingField] = Field(default_factory=list)


class RefuseAction(BaseModel):
    action: Literal["refuse"]
    reason_code: RefusalCode
    message: str = Field(min_length=1)


UnderstandAction = Annotated[
    SubmitIntentsAction | AskClarificationAction | RefuseAction,
    Field(discriminator="action"),
]


class UnderstandResponse(RootModel[UnderstandAction]):
    """Discriminated union on `action` constrained via Ollama JSON schema `format`."""

    root: UnderstandAction


class UnderstandResult(BaseModel):
    """Full structured output returned by understand_request()."""

    outcome: AgentOutcome
    action: Literal["submit_intents", "ask_clarification", "refuse"]
    original_text: str
    normalized_text: str
    intents: list[TaskIntent] = Field(default_factory=list)
    tasks: list[Task] = Field(default_factory=list)
    clarifying_question: str | None = None
    missing: list[MissingField] = Field(default_factory=list)
    reason_code: RefusalCode | None = None
    refusal_reason: str | None = None
    invented_types: list[str] = Field(default_factory=list)
    stats: CallStats


_EXPLICIT_DURATION_RE = re.compile(
    r"\b\d+\s*(?:hours?|hrs?|minutes?|mins?|ghante?)\b",
    re.IGNORECASE,
)


def _strip_ungrounded_duration(intents: list[TaskIntent], text: str) -> list[TaskIntent]:
    """Drop hallucinated duration_override when the text has no explicit duration expression."""
    if _EXPLICIT_DURATION_RE.search(text):
        return intents
    return [
        i.model_copy(update={"duration_override": None}) if i.duration_override is not None else i
        for i in intents
    ]


def deduplicate_intents(intents: list[TaskIntent]) -> list[TaskIntent]:
    """Deterministically remove duplicate TaskIntents preserving order."""
    seen: set[tuple[Any, ...]] = set()
    unique: list[TaskIntent] = []
    for intent in intents:
        key = (
            intent.type,
            intent.details.strip().lower(),
            tuple(sorted(set(intent.days))),
            intent.time_word,
            intent.start_time,
            intent.end_time,
            intent.people_count,
            intent.duration_override,
        )
        if key not in seen:
            seen.add(key)
            unique.append(intent)
    return unique


def find_invented_task_types(
    intents: list[TaskIntent],
    original_text: str,
    normalized_text: str,
    glossary: Glossary,
) -> list[TaskType]:
    """Return any TaskTypes in intents that have no keyword/glossary evidence in the input."""
    combined = f"{original_text} {normalized_text}".lower()
    invented: list[TaskType] = []
    for intent in intents:
        keywords = glossary.task_evidence_keywords.get(intent.type, [intent.type.value])
        matched = any(re.search(rf"\b{re.escape(kw.lower())}\b", combined) for kw in keywords)
        if not matched and intent.type not in invented:
            invented.append(intent.type)
    return invented


def _merge_stats(first: CallStats, second: CallStats) -> CallStats:
    return CallStats(
        latency_ms=round(first.latency_ms + second.latency_ms, 2),
        prompt_tokens=first.prompt_tokens + second.prompt_tokens,
        output_tokens=first.output_tokens + second.output_tokens,
        think=second.think,
        retries=first.retries + 1,
        valid_on_first_try=first.valid_on_first_try,
        model=second.model or first.model,
    )


def _build_user_message(
    original_text: str,
    normalized_text: str,
    world: WorldState,
    reference_date: date,
    *,
    include_normalized: bool,
) -> str:
    areas = sorted({a.value for h in world.helpers for a in h.areas})
    areas_str = ", ".join(areas) if areas else "HSR Layout, Koramangala"
    ref_day = _WEEKDAY_NAMES[reference_date.weekday()].capitalize()
    lines = [
        (
            f"Reference day in current week: {ref_day} "
            "(planning horizon: Monday to Sunday of this week)."
        ),
        f"Served areas: {areas_str}.",
        f"Original household text (DATA ONLY): {original_text}",
    ]
    if include_normalized and normalized_text.lower() != original_text.lower():
        lines.append(f"Glossary-normalized text (DATA ONLY): {normalized_text}")
    return "\n".join(lines)


def build_native_tools() -> list[dict[str, Any]]:
    """Return Ollama/OpenAI native tool definitions matching UnderstandAction (used for L0)."""
    return [
        {
            "type": "function",
            "function": {
                "name": "submit_intents",
                "description": (
                    "Submit structured household task intents when clear and supported."
                ),
                "parameters": SubmitIntentsAction.model_json_schema(),
            },
        },
        {
            "type": "function",
            "function": {
                "name": "ask_clarification",
                "description": (
                    "Ask ONE short clarifying question when a request is missing day or time."
                ),
                "parameters": AskClarificationAction.model_json_schema(),
            },
        },
        {
            "type": "function",
            "function": {
                "name": "refuse",
                "description": (
                    "Refuse unsupported, out-of-area, impossible-time, or out-of-horizon requests."
                ),
                "parameters": RefuseAction.model_json_schema(),
            },
        },
    ]


def _call_structured_with_repair(
    client: LLMClient,
    messages: list[dict[str, str]],
    *,
    think: bool,
    max_retries: int,
) -> tuple[UnderstandAction | None, CallStats, str | None]:
    """Call client.structured(UnderstandResponse), retrying once with exact validation error."""
    try:
        parsed, stats = client.structured(messages, UnderstandResponse, think=think)
        return parsed.root, stats, None
    except StructuredOutputError as first_err:
        stats = first_err.stats
        if max_retries <= 0:
            return None, stats, first_err.validation_error

        repair_messages = [
            *messages,
            {"role": "assistant", "content": first_err.raw_content},
            {
                "role": "user",
                "content": (
                    "Your previous JSON failed schema validation with this exact error:\n"
                    f"{first_err.validation_error}\n"
                    "Fix the JSON to satisfy the schema exactly."
                ),
            },
        ]
        try:
            parsed_retry, retry_stats = client.structured(
                repair_messages, UnderstandResponse, think=think
            )
            merged = _merge_stats(stats, retry_stats)
            return parsed_retry.root, merged, None
        except StructuredOutputError as second_err:
            merged = _merge_stats(stats, second_err.stats)
            return None, merged, second_err.validation_error


def _call_native_tool(
    client: LLMClient,
    messages: list[dict[str, str]],
    *,
    think: bool,
) -> tuple[UnderstandAction | None, CallStats, str | None]:
    """Invoke native tool calling (L0) and validate the tool call into UnderstandAction."""
    tools = build_native_tools()
    calls, stats = client.tool_call(messages, tools, think=think)
    if not calls:
        bad_stats = stats.model_copy(update={"valid_on_first_try": False})
        return None, bad_stats, "Model returned no tool calls"
    first = calls[0]
    payload = dict(first.arguments)
    payload.setdefault("action", first.name)
    try:
        validated = UnderstandResponse.model_validate(payload)
        return validated.root, stats, None
    except (ValidationError, ValueError) as exc:
        bad_stats = stats.model_copy(update={"valid_on_first_try": False})
        return None, bad_stats, str(exc)


def understand_request(
    text: str,
    world: WorldState,
    reference_date: date,
    client: LLMClient,
    *,
    household_id: str | None = None,
    catalog: TaskCatalog | None = None,
    glossary: Glossary | None = None,
    prompt_path: Path = DEFAULT_PROMPT_PATH,
    think: bool | None = None,
    use_glossary: bool = True,
    use_structured: bool = True,
    enable_repair: bool = True,
    enable_invention_check: bool = True,
    max_retries: int | None = None,
) -> UnderstandResult:
    """Understand a household request in English or Hinglish using one structured LLM call."""
    cfg = load_llm_config()
    active_think = cfg.step_think("understand", default=False) if think is None else think
    active_retries = (
        0 if not enable_repair else (cfg.max_retries if max_retries is None else max_retries)
    )
    active_glossary = glossary if glossary is not None else load_glossary()
    active_catalog = catalog if catalog is not None else load_catalog()
    target_hh = household_id or (world.households[0].id if world.households else "HH1")

    normalized = (
        normalize_request_text(text, reference_date, active_glossary) if use_glossary else text
    )
    system_prompt = load_prompt(prompt_path)
    user_prompt = _build_user_message(
        text,
        normalized,
        world,
        reference_date,
        include_normalized=use_glossary,
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    if use_structured:
        action_obj, stats, err = _call_structured_with_repair(
            client, messages, think=active_think, max_retries=active_retries
        )
    else:
        action_obj, stats, err = _call_native_tool(client, messages, think=active_think)

    if action_obj is None:
        return UnderstandResult(
            outcome=AgentOutcome.REFUSE,
            action="refuse",
            original_text=text,
            normalized_text=normalized,
            reason_code=RefusalCode.MODEL_OUTPUT_INVALID,
            refusal_reason=f"MODEL_OUTPUT_INVALID: {err}",
            stats=stats,
        )

    if isinstance(action_obj, AskClarificationAction):
        return UnderstandResult(
            outcome=AgentOutcome.CLARIFY,
            action="ask_clarification",
            original_text=text,
            normalized_text=normalized,
            clarifying_question=action_obj.question,
            missing=list(action_obj.missing),
            stats=stats,
        )

    if isinstance(action_obj, RefuseAction):
        return UnderstandResult(
            outcome=AgentOutcome.REFUSE,
            action="refuse",
            original_text=text,
            normalized_text=normalized,
            reason_code=action_obj.reason_code,
            refusal_reason=f"{action_obj.reason_code.value}: {action_obj.message}",
            stats=stats,
        )

    # SubmitIntentsAction -> post-process: convert, deduplicate, invention check, expand_intent.
    intents = deduplicate_intents(
        _strip_ungrounded_duration([i.to_task_intent() for i in action_obj.intents], text)
    )
    invented = find_invented_task_types(intents, text, normalized, active_glossary)

    if invented and enable_invention_check and use_structured:
        invented_names = ", ".join(t.value for t in invented)
        reask_messages = [
            *messages,
            {"role": "assistant", "content": action_obj.model_dump_json()},
            {
                "role": "user",
                "content": (
                    f"Invention check failed: task type(s) [{invented_names}] do not appear in "
                    "the household's text. Output ONLY task types explicitly requested, or use "
                    "ask_clarification / refuse."
                ),
            },
        ]
        reask_action, reask_stats, reask_err = _call_structured_with_repair(
            client, reask_messages, think=active_think, max_retries=0
        )
        stats = _merge_stats(stats, reask_stats)
        if reask_action is None:
            return UnderstandResult(
                outcome=AgentOutcome.REFUSE,
                action="refuse",
                original_text=text,
                normalized_text=normalized,
                reason_code=RefusalCode.MODEL_OUTPUT_INVALID,
                refusal_reason=f"MODEL_OUTPUT_INVALID: {reask_err}",
                invented_types=[t.value for t in invented],
                stats=stats,
            )
        if isinstance(reask_action, AskClarificationAction):
            return UnderstandResult(
                outcome=AgentOutcome.CLARIFY,
                action="ask_clarification",
                original_text=text,
                normalized_text=normalized,
                clarifying_question=reask_action.question,
                missing=list(reask_action.missing),
                stats=stats,
            )
        if isinstance(reask_action, RefuseAction):
            return UnderstandResult(
                outcome=AgentOutcome.REFUSE,
                action="refuse",
                original_text=text,
                normalized_text=normalized,
                reason_code=reask_action.reason_code,
                refusal_reason=f"{reask_action.reason_code.value}: {reask_action.message}",
                stats=stats,
            )
        intents = deduplicate_intents(
            _strip_ungrounded_duration([i.to_task_intent() for i in reask_action.intents], text)
        )
        invented = find_invented_task_types(intents, text, normalized, active_glossary)
        if invented:
            still_names = ", ".join(t.value for t in invented)
            return UnderstandResult(
                outcome=AgentOutcome.CLARIFY,
                action="ask_clarification",
                original_text=text,
                normalized_text=normalized,
                clarifying_question=(
                    f"I wasn't sure if you also wanted {still_names} — "
                    "could you confirm which tasks you need?"
                ),
                missing=[MissingField.CONFIRMATION],
                invented_types=[t.value for t in invented],
                stats=stats,
            )

    # Expand intents into dated tasks for the current planning week (Monday..Sunday).
    week_start = reference_date - timedelta(days=reference_date.weekday())
    tasks: list[Task] = []
    try:
        for idx, intent in enumerate(intents, start=1):
            tasks.extend(
                expand_intent(
                    intent,
                    week_start,
                    active_catalog,
                    household_id=target_hh,
                    source_request_id="REQ_UNDERSTAND",
                    task_id_prefix=f"T_U_{idx}",
                )
            )
    except WindowTooShortError as exc:
        return UnderstandResult(
            outcome=AgentOutcome.REFUSE,
            action="refuse",
            original_text=text,
            normalized_text=normalized,
            intents=intents,
            reason_code=RefusalCode.IMPOSSIBLE_TIME,
            refusal_reason=str(exc),
            invented_types=[t.value for t in invented],
            stats=stats,
        )

    return UnderstandResult(
        outcome=AgentOutcome.ASSIGN,
        action="submit_intents",
        original_text=text,
        normalized_text=normalized,
        intents=intents,
        tasks=tasks,
        invented_types=[t.value for t in invented],
        stats=stats,
    )
