"""Rules-only English request parser (keywords and regex, no LLM).

Maps structured English household requests to TaskIntent objects. Has no CLARIFY
capability: any ambiguous, Hinglish, or unrecognized request returns REFUSE with
reason UNPARSEABLE.
"""

from __future__ import annotations

import re
from datetime import time

from pydantic import BaseModel, Field

from homeops.models import AgentOutcome, TaskType
from homeops.time_rules import TaskIntent, TimeWord

DEFAULT_FULL_DAY_START = time(8, 0)
DEFAULT_FULL_DAY_END = time(21, 0)

_AMBIGUITY_RE = re.compile(
    r"\b(?:sometime|whenever|anytime|any\s+time|maybe|some\s+day|not\s+sure|flexible)\b",
    re.IGNORECASE,
)

# Common Hinglish markers so mixed Hinglish clauses are honestly refused as UNPARSEABLE.
_HINGLISH_RE = re.compile(
    r"\b(?:subah|shaam|sham|dopahar|raat|kal|aaj|parso|roz|baje|khana|safai|kapde|bartan|didi|bhaiya|karna|karwana|banana)\b",
    re.IGNORECASE,
)

_TASK_PATTERNS: tuple[tuple[TaskType, re.Pattern[str]], ...] = (
    (
        TaskType.DEEP_CLEANING,
        re.compile(r"\b(?:deep[\s-]+clean(?:ing)?|thorough\s+clean(?:ing)?)\b", re.IGNORECASE),
    ),
    (
        TaskType.DISHWASHING,
        re.compile(
            r"\b(?:dish\s*wash(?:ing)?|wash(?:ing)?\s+(?:the\s+)?dishes|dishes|utensils)\b",
            re.IGNORECASE,
        ),
    ),
    (
        TaskType.LAUNDRY,
        re.compile(
            r"\b(?:laundry|wash(?:ing)?\s+(?:the\s+)?clothes|wash\s+and\s+fold)\b",
            re.IGNORECASE,
        ),
    ),
    (
        TaskType.IRONING,
        re.compile(r"\b(?:iron(?:ing)?|press(?:ing)?\s+(?:the\s+)?clothes)\b", re.IGNORECASE),
    ),
    (
        TaskType.COOKING,
        re.compile(
            r"\b(?:cook(?:ing)?|meal\s+prep|(?:make|prepare)\s+(?:breakfast|lunch|dinner|meals?))\b",
            re.IGNORECASE,
        ),
    ),
    (
        TaskType.CLEANING,
        re.compile(
            r"\b(?:clean(?:ing)?|sweep(?:ing)?|mop(?:ping)?|dust(?:ing)?|tidy(?:ing)?)\b",
            re.IGNORECASE,
        ),
    ),
)

_DETAIL_PATTERNS: dict[TaskType, tuple[tuple[str, re.Pattern[str]], ...]] = {
    TaskType.DEEP_CLEANING: (
        ("full_home", re.compile(r"\b(?:full\s+home|entire\s+(?:home|house|flat|apt))\b", re.I)),
        ("kitchen", re.compile(r"\bkitchen\b", re.I)),
        ("bathroom", re.compile(r"\bbathrooms?\b", re.I)),
    ),
    TaskType.CLEANING: (
        ("full_home", re.compile(r"\b(?:full\s+home|entire\s+(?:home|house|flat|apt))\b", re.I)),
        ("living_room", re.compile(r"\bliving\s+room\b", re.I)),
        ("bathroom", re.compile(r"\bbathrooms?\b", re.I)),
        ("daily", re.compile(r"\bdaily\b", re.I)),
    ),
    TaskType.LAUNDRY: (("wash_and_fold", re.compile(r"\bwash\s+and\s+fold\b", re.I)),),
    TaskType.IRONING: (("weekly_clothes", re.compile(r"\bweekly\b", re.I)),),
    TaskType.COOKING: (
        ("breakfast", re.compile(r"\bbreakfast\b", re.I)),
        ("lunch", re.compile(r"\blunch\b", re.I)),
        ("dinner", re.compile(r"\bdinner\b", re.I)),
    ),
    TaskType.DISHWASHING: (
        ("after_meal", re.compile(r"\bafter\s+(?:meal|dinner|lunch|breakfast)\b", re.I)),
    ),
}

_DAY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("daily", re.compile(r"\b(?:daily|every\s+day|everyday)\b", re.IGNORECASE)),
    (
        "weekdays",
        re.compile(r"\b(?:weekdays?|mon(?:day)?\s*(?:to|-)\s*fri(?:day)?)\b", re.IGNORECASE),
    ),
    (
        "weekend",
        re.compile(r"\b(?:weekends?|sat(?:urday)?\s*(?:to|-)\s*sun(?:day)?)\b", re.IGNORECASE),
    ),
    ("monday", re.compile(r"\b(?:mondays?|mon)\b", re.IGNORECASE)),
    ("tuesday", re.compile(r"\b(?:tuesdays?|tues?)\b", re.IGNORECASE)),
    ("wednesday", re.compile(r"\b(?:wednesdays?|wed)\b", re.IGNORECASE)),
    ("thursday", re.compile(r"\b(?:thursdays?|thurs?|thu)\b", re.IGNORECASE)),
    ("friday", re.compile(r"\b(?:fridays?|fri)\b", re.IGNORECASE)),
    ("saturday", re.compile(r"\b(?:saturdays?|sat)\b", re.IGNORECASE)),
    ("sunday", re.compile(r"\b(?:sundays?|sun)\b", re.IGNORECASE)),
)

_LEADING_DAY_RE = re.compile(
    r"^(?:and\s+)?(?:mondays?|mon|tuesdays?|tues?|wednesdays?|wed|thursdays?|thurs?|thu|"
    r"fridays?|fri|saturdays?|sat|sundays?|sun)\b",
    re.IGNORECASE,
)

_TIME_RANGE_RE = re.compile(
    r"(?:\b(?:from|between)\s+)?"
    r"(?P<sh>\d{1,2})(?::(?P<sm>\d{2}))?\s*(?P<sampm>am|pm)?"
    r"\s*(?:to|-|–|and)\s*"
    r"(?P<eh>\d{1,2})(?::(?P<em>\d{2}))?\s*(?P<eampm>am|pm)?\b",
    re.IGNORECASE,
)

_TIME_WORD_PATTERNS: tuple[tuple[TimeWord, re.Pattern[str]], ...] = (
    (TimeWord.MORNING, re.compile(r"\bmornings?\b", re.IGNORECASE)),
    (TimeWord.AFTERNOON, re.compile(r"\bafternoons?\b", re.IGNORECASE)),
    (TimeWord.EVENING, re.compile(r"\b(?:evenings?|nights?)\b", re.IGNORECASE)),
)

_MEAL_TO_TIME_WORD: dict[str, TimeWord] = {
    "breakfast": TimeWord.MORNING,
    "lunch": TimeWord.AFTERNOON,
    "dinner": TimeWord.EVENING,
}

_PEOPLE_RE = re.compile(
    r"\bfor\s+(\d+)\s*(?:people|persons|guests|members|pax)?\b",
    re.IGNORECASE,
)

_DURATION_HOURS_RE = re.compile(r"\b(\d+)\s*(?:hours?|hrs?)\b", re.IGNORECASE)
_DURATION_MINS_RE = re.compile(r"\b(\d+)\s*(?:minutes?|mins?)\b", re.IGNORECASE)


class ParseResult(BaseModel):
    """Structured output of the rules-only baseline parser."""

    outcome: AgentOutcome
    intents: list[TaskIntent] = Field(default_factory=list)
    refusal_reason: str | None = None


def _has_task_keyword(text: str) -> bool:
    return any(pat.search(text) is not None for _, pat in _TASK_PATTERNS)


def _split_clauses(request_text: str) -> list[str]:
    """Split multi-task English requests into individual task clauses."""
    raw_segments: list[str] = []
    for block in re.split(r"[;\n]+", request_text):
        for piece in block.split(","):
            cleaned = piece.strip()
            if cleaned:
                raw_segments.append(cleaned)

    # Re-join comma-separated day lists such as "Mon, Wed and Fri".
    merged: list[str] = []
    for seg in raw_segments:
        if merged and not _has_task_keyword(seg) and _LEADING_DAY_RE.match(seg):
            merged[-1] = f"{merged[-1]}, {seg}"
        else:
            merged.append(seg)

    # Also split on " and " when the right side begins a new task clause.
    final_clauses: list[str] = []
    for clause in merged:
        parts = re.split(r"\s+and\s+", clause, flags=re.IGNORECASE)
        acc = parts[0]
        for nxt in parts[1:]:
            if _has_task_keyword(nxt) and _has_task_keyword(acc):
                final_clauses.append(acc.strip())
                acc = nxt
            else:
                acc = f"{acc} and {nxt}"
        final_clauses.append(acc.strip())
    return [c for c in final_clauses if c]


def _to_24h(hour: int, minute: int, ampm: str | None) -> time | None:
    if minute < 0 or minute > 59:
        return None
    if ampm is None:
        if 0 <= hour <= 23:
            return time(hour, minute)
        return None
    marker = ampm.lower()
    if hour < 1 or hour > 12:
        return None
    if marker == "am":
        return time(0 if hour == 12 else hour, minute)
    return time(12 if hour == 12 else hour + 12, minute)


def _extract_time_range(clause: str) -> tuple[time, time] | None:
    for match in _TIME_RANGE_RE.finditer(clause):
        sh = int(match.group("sh"))
        sm = int(match.group("sm") or 0)
        eh = int(match.group("eh"))
        em = int(match.group("em") or 0)
        sampm = match.group("sampm")
        eampm = match.group("eampm")

        # Require am/pm or HH:MM colon so bare numbers aren't parsed as clock times.
        has_clock_cue = (
            sampm is not None
            or eampm is not None
            or match.group("sm") is not None
            or match.group("em") is not None
        )
        if not has_clock_cue:
            continue

        if sampm is None and eampm is not None:
            sampm = "am" if eampm.lower() == "pm" and sh > eh and sh <= 11 else eampm

        start_t = _to_24h(sh, sm, sampm)
        end_t = _to_24h(eh, em, eampm)
        if start_t is None or end_t is None:
            continue
        if end_t <= start_t:
            return None
        return (start_t, end_t)
    return None


def _extract_task_and_details(clause: str) -> tuple[TaskType, str] | None:
    for task_type, pattern in _TASK_PATTERNS:
        if pattern.search(clause):
            detail = ""
            for detail_key, detail_pat in _DETAIL_PATTERNS.get(task_type, ()):
                if detail_pat.search(clause):
                    detail = detail_key
                    break
            return task_type, detail
    return None


def _extract_days(clause: str) -> list[str]:
    found: list[str] = []
    for canonical, pat in _DAY_PATTERNS:
        if pat.search(clause):
            found.append(canonical)
    return found


def _extract_time_word(clause: str, details: str) -> TimeWord | None:
    for tw, pat in _TIME_WORD_PATTERNS:
        if pat.search(clause):
            return tw
    return _MEAL_TO_TIME_WORD.get(details)


def _extract_duration_override(clause: str) -> int | None:
    hours_match = _DURATION_HOURS_RE.search(clause)
    if hours_match:
        val = int(hours_match.group(1))
        if val > 0:
            return val * 60
    mins_match = _DURATION_MINS_RE.search(clause)
    if mins_match:
        val = int(mins_match.group(1))
        if val > 0:
            return val
    return None


def parse_request(request_text: str) -> ParseResult:
    """Parse an English request string into TaskIntents using rules and regex."""
    text = request_text.strip()
    if not text:
        return ParseResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason="UNPARSEABLE: request text is empty",
        )
    if _AMBIGUITY_RE.search(text):
        return ParseResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason="UNPARSEABLE: ambiguous phrasing requires clarification",
        )
    if _HINGLISH_RE.search(text):
        return ParseResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason=(
                "UNPARSEABLE: Hinglish input is not supported by the English rules parser"
            ),
        )

    clauses = _split_clauses(text)
    if not clauses:
        return ParseResult(
            outcome=AgentOutcome.REFUSE,
            refusal_reason="UNPARSEABLE: no clauses found",
        )

    intents: list[TaskIntent] = []
    for clause in clauses:
        task_info = _extract_task_and_details(clause)
        if task_info is None:
            return ParseResult(
                outcome=AgentOutcome.REFUSE,
                refusal_reason=f"UNPARSEABLE: unrecognized task in clause {clause!r}",
            )
        task_type, details = task_info

        days = _extract_days(clause)
        if not days:
            return ParseResult(
                outcome=AgentOutcome.REFUSE,
                refusal_reason=f"UNPARSEABLE: missing day specifier in clause {clause!r}",
            )

        explicit_range = _extract_time_range(clause)
        time_word: TimeWord | None = None
        start_time: time | None = None
        end_time: time | None = None
        if explicit_range is not None:
            start_time, end_time = explicit_range
        else:
            time_word = _extract_time_word(clause, details)
            if time_word is None:
                # Day is explicit without a time-of-day (e.g. "laundry Tuesdays and Fridays").
                start_time = DEFAULT_FULL_DAY_START
                end_time = DEFAULT_FULL_DAY_END

        people_match = _PEOPLE_RE.search(clause)
        people_count = int(people_match.group(1)) if people_match else None
        if people_count is not None and people_count <= 0:
            return ParseResult(
                outcome=AgentOutcome.REFUSE,
                refusal_reason=f"UNPARSEABLE: invalid people count in clause {clause!r}",
            )

        duration_override = _extract_duration_override(clause)
        intents.append(
            TaskIntent(
                type=task_type,
                details=details,
                days=days,
                time_word=time_word,
                start_time=start_time,
                end_time=end_time,
                people_count=people_count,
                duration_override=duration_override,
            )
        )

    return ParseResult(outcome=AgentOutcome.ASSIGN, intents=intents)
