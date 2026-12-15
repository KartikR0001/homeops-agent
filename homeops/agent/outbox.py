"""WhatsApp-style outbox message generation with deterministic fact-checking."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from homeops.agent.understand import Glossary, load_glossary, load_prompt
from homeops.constraints import WorldState
from homeops.llm.client import CallStats, LLMClient, StructuredOutputError
from homeops.models import Booking, BookingStatus, Helper, Language, OutboxMessage, Task
from homeops.time_rules import IST

logger = logging.getLogger(__name__)

DEFAULT_OUTBOX_PROMPT_PATH = (
    Path(__file__).resolve().parent.parent.parent / "prompts" / "outbox_v1.md"
)

_DAY_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (0, re.compile(r"\b(?:mon|monday)\b", re.IGNORECASE)),
    (1, re.compile(r"\b(?:tue|tues|tuesday)\b", re.IGNORECASE)),
    (2, re.compile(r"\b(?:wed|wednesday)\b", re.IGNORECASE)),
    (3, re.compile(r"\b(?:thu|thur|thurs|thursday)\b", re.IGNORECASE)),
    (4, re.compile(r"\b(?:fri|friday)\b", re.IGNORECASE)),
    (5, re.compile(r"\b(?:sat|saturday)\b", re.IGNORECASE)),
    (6, re.compile(r"\b(?:sun|sunday)\b", re.IGNORECASE)),
)
_WEEKDAYS_RANGE_RE = re.compile(r"\b(?:mon\s*[-–to]+\s*fri|weekdays?)\b", re.IGNORECASE)
_WEEKEND_RANGE_RE = re.compile(r"\b(?:sat\s*[-–to]+\s*sun|weekends?)\b", re.IGNORECASE)
_DAILY_RE = re.compile(r"\b(?:daily|every\s+day|roz)\b", re.IGNORECASE)

_TIME_24H_RE = re.compile(r"\b(?P<h>[01]?\d|2[0-3]):(?P<m>[0-5]\d)\b")
_TIME_12H_RE = re.compile(
    r"\b(?P<h>1[0-2]|0?[1-9])(?::(?P<m>[0-5]\d))?\s*(?P<ampm>am|pm)\b",
    re.IGNORECASE,
)


class OutboxDraft(BaseModel):
    """Structured LLM response for a single WhatsApp-style outbox message."""

    text: str = Field(min_length=1, max_length=800)


class FactCheckResult(BaseModel):
    """Deterministic fact-check verdict on a generated outbox message."""

    ok: bool
    errors: list[str] = Field(default_factory=list)


def detect_language(original_text: str, glossary: Glossary | None = None) -> Language:
    """Detect whether a household request was written in Hinglish or English."""
    active_glossary = glossary if glossary is not None else load_glossary()
    for rule in active_glossary.replacements:
        if re.search(rule.pattern, original_text, flags=re.IGNORECASE):
            return Language.HINGLISH
    return Language.EN


def _normalize_helpers(
    helpers: WorldState | dict[str, Helper] | list[Helper] | None,
) -> dict[str, Helper]:
    if helpers is None:
        return {}
    if isinstance(helpers, WorldState):
        return helpers.helper_map()
    if isinstance(helpers, dict):
        return helpers
    return {h.id: h for h in helpers}


def _extract_mentioned_days(message: str) -> set[int]:
    days: set[int] = set()
    if _WEEKDAYS_RANGE_RE.search(message):
        days.update({0, 1, 2, 3, 4})
    if _WEEKEND_RANGE_RE.search(message):
        days.update({5, 6})
    if _DAILY_RE.search(message):
        days.update({0, 1, 2, 3, 4, 5, 6})
    for day_idx, pat in _DAY_PATTERNS:
        if pat.search(message):
            days.add(day_idx)
    return days


def _extract_mentioned_times(message: str) -> set[time]:
    found: set[time] = set()
    # First parse 12-hour am/pm times (and mask them so HH:MM am/pm isn't double-parsed as 24h).
    masked = message
    for match in _TIME_12H_RE.finditer(message):
        hour = int(match.group("h"))
        minute = int(match.group("m") or 0)
        ampm = match.group("ampm").lower()
        h24 = (0 if hour == 12 else hour) if ampm == "am" else (12 if hour == 12 else hour + 12)
        found.add(time(h24, minute))
    masked = _TIME_12H_RE.sub(" ", masked)

    for match in _TIME_24H_RE.finditer(masked):
        found.add(time(int(match.group("h")), int(match.group("m"))))
    return found


def check_message_facts(
    message: str,
    bookings: list[Booking],
    helpers: WorldState | dict[str, Helper] | list[Helper] | None = None,
    *,
    allowed_mentioned_helper_ids: set[str] | None = None,
) -> FactCheckResult:
    """Deterministically verify that every helper name, day, and time matches bookings."""
    if not bookings:
        return FactCheckResult(ok=True, errors=[])

    errors: list[str] = []
    helper_map = _normalize_helpers(helpers)
    msg_lower = message.lower()

    # 1. Helper names: every booked helper must appear; no unbooked known helper may appear
    # (except explicitly allowed_mentioned_helper_ids such as a replaced/unavailable helper).
    booked_helper_ids = {b.helper_id for b in bookings}
    permitted_ids = booked_helper_ids | (allowed_mentioned_helper_ids or set())
    permitted_names = {helper_map[hid].name.lower() for hid in permitted_ids if hid in helper_map}
    for hid in sorted(booked_helper_ids):
        if hid in helper_map:
            name = helper_map[hid].name
            if not re.search(rf"\b{re.escape(name.lower())}\b", msg_lower):
                errors.append(f"Missing helper name: {name}")

    for hid, helper in sorted(helper_map.items()):
        if hid in permitted_ids:
            continue
        other_name = helper.name.lower()
        if re.search(rf"\b{re.escape(other_name)}\b", msg_lower):
            errors.append(f"Unexpected helper name mentioned: {helper.name}")
            continue
        # Also catch wrong first name if no permitted helper shares that first name.
        first_token = other_name.split()[0]
        permitted_firsts = {bn.split()[0] for bn in permitted_names}
        if first_token not in permitted_firsts and re.search(
            rf"\b{re.escape(first_token)}\b", msg_lower
        ):
            errors.append(f"Unexpected helper first name mentioned: {helper.name}")

    # 2. Days: every booked weekday must be mentioned, and no unbooked weekday may appear.
    expected_days = {b.start.astimezone(IST).weekday() for b in bookings}
    mentioned_days = _extract_mentioned_days(message)
    missing_days = sorted(expected_days - mentioned_days)
    extra_days = sorted(mentioned_days - expected_days)
    if missing_days:
        errors.append(f"Missing booked weekday(s): {missing_days}")
    if extra_days:
        errors.append(f"Unexpected weekday(s) mentioned: {extra_days}")

    # 3. Times: every start time must appear, and no fabricated time outside booking start/end.
    expected_starts = {
        b.start.astimezone(IST).time().replace(second=0, microsecond=0) for b in bookings
    }
    allowed_times = expected_starts | {
        b.end.astimezone(IST).time().replace(second=0, microsecond=0) for b in bookings
    }
    mentioned_times = _extract_mentioned_times(message)
    missing_starts = sorted(expected_starts - mentioned_times)
    extra_times = sorted(mentioned_times - allowed_times)
    if missing_starts:
        errors.append(
            "Missing booking start time(s): "
            + ", ".join(t.strftime("%H:%M") for t in missing_starts)
        )
    if extra_times:
        errors.append(
            "Unexpected time(s) mentioned: " + ", ".join(t.strftime("%H:%M") for t in extra_times)
        )

    return FactCheckResult(ok=len(errors) == 0, errors=errors)


def render_template_message(
    bookings: list[Booking],
    tasks: list[Task],
    world: WorldState,
    language: Language,
) -> str:
    """Render a deterministic WhatsApp-style template guaranteed to pass check_message_facts."""
    task_map = {t.id: t for t in tasks}
    helper_map = world.helper_map()
    ordered = sorted(bookings, key=lambda b: (b.start, b.id))

    parts: list[str] = []
    any_pending = False
    for b in ordered:
        t = task_map.get(b.task_id)
        t_label = t.type.value.replace("_", " ") if t is not None else "task"
        h_name = helper_map[b.helper_id].name if b.helper_id in helper_map else b.helper_id
        s_ist = b.start.astimezone(IST)
        e_ist = b.end.astimezone(IST)
        if b.status == BookingStatus.PENDING_APPROVAL:
            any_pending = True
        parts.append(f"{s_ist.strftime('%a %H:%M')}-{e_ist.strftime('%H:%M')} {t_label} ({h_name})")

    body = "; ".join(parts)
    if language == Language.HINGLISH:
        suffix = " (approval pending hai)" if any_pending else ""
        return f"HomeOps update: {body}{suffix}."
    suffix = " (pending approval)" if any_pending else ""
    return f"HomeOps update: {body}{suffix}."


def generate_outbox_messages(
    bookings: list[Booking],
    tasks: list[Task],
    world: WorldState,
    original_text: str,
    week_start: date,
    client: LLMClient,
    *,
    prompt_path: Path = DEFAULT_OUTBOX_PROMPT_PATH,
    id_prefix: str = "MSG",
    trace_sink: dict[str, Any] | None = None,
) -> list[OutboxMessage]:
    """Generate one verified OutboxMessage per affected household (non-thinking LLM + fallback)."""
    task_map = {t.id: t for t in tasks}
    helper_map = world.helper_map()
    language = detect_language(original_text)
    system_prompt = load_prompt(prompt_path)

    by_household: dict[str, list[Booking]] = defaultdict(list)
    for b in bookings:
        t = task_map.get(b.task_id)
        if t is not None:
            by_household[t.household_id].append(b)

    messages_out: list[OutboxMessage] = []
    stats_acc: list[CallStats] = []
    fallbacks: list[dict[str, Any]] = []
    created_at = datetime.combine(week_start, time(8, 0), tzinfo=IST)

    for idx, hh_id in enumerate(sorted(by_household), start=1):
        hh_bookings = sorted(by_household[hh_id], key=lambda b: (b.start, b.id))
        summary_rows = [
            (
                f"- {b.start.astimezone(IST).strftime('%a %H:%M')}-"
                f"{b.end.astimezone(IST).strftime('%H:%M')}: "
                f"{task_map[b.task_id].type.value} with "
                f"{helper_map[b.helper_id].name if b.helper_id in helper_map else b.helper_id} "
                f"[{b.status.value}]"
            )
            for b in hh_bookings
        ]
        user_msg = (
            f"Language: {language.value}\n"
            f"Household: {hh_id}\n"
            "Confirmed bookings:\n" + "\n".join(summary_rows)
        )
        llm_messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_msg},
        ]

        draft_text: str | None = None
        fallback_reason: list[str] = []
        try:
            draft, st = client.structured(llm_messages, OutboxDraft, think=False)
            stats_acc.append(st)
            fact_res = check_message_facts(draft.text, hh_bookings, world)
            if fact_res.ok:
                draft_text = draft.text.strip()
            else:
                fallback_reason = fact_res.errors
        except StructuredOutputError as exc:
            stats_acc.append(exc.stats)
            fallback_reason = [f"StructuredOutputError: {exc.validation_error}"]

        if draft_text is None:
            logger.warning(
                "Outbox fact check failed for %s (%s); falling back to template",
                hh_id,
                "; ".join(fallback_reason),
            )
            fallbacks.append({"household_id": hh_id, "errors": fallback_reason})
            draft_text = render_template_message(hh_bookings, tasks, world, language)

        messages_out.append(
            OutboxMessage(
                id=f"{id_prefix}_{idx}",
                household_id=hh_id,
                text=draft_text,
                language=language,
                created_at=created_at,
                related_booking_ids=[b.id for b in hh_bookings],
            )
        )

    if trace_sink is not None:
        total_msgs = len(messages_out)
        trace_sink.update(
            {
                "prompt_version": prompt_path.name,
                "language": language.value,
                "messages_generated": total_msgs,
                "fallback_count": len(fallbacks),
                "fallback_rate": round(len(fallbacks) / total_msgs, 4) if total_msgs else 0.0,
                "fallbacks": fallbacks,
                "latency_ms": round(sum(s.latency_ms for s in stats_acc), 2),
                "prompt_tokens": sum(s.prompt_tokens for s in stats_acc),
                "output_tokens": sum(s.output_tokens for s in stats_acc),
            }
        )

    return messages_out
