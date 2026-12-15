"""Scripted DEMO_MODE client. No model runs.

Request and disruption parsing come from saved example answers in demo_replay.json.
Helper assignments and household messages are filled in by the code below.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from homeops.llm.client import (
    CallStats,
    FakeLLMClient,
    LLMConfig,
    ToolCall,
    load_llm_config,
)

T = TypeVar("T", bound=BaseModel)

DEFAULT_DEMO_FIXTURES_PATH = (
    Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "llm" / "demo_replay.json"
)
DEMO_MODE_NOTE = (
    "scripted demo: no model is running, so only the example requests work. "
    "Run it locally with Ollama to use Qwen3 8B."
)


class DemoModeUnrecordedError(ValueError):
    """Raised when a free-typed request in DEMO_MODE has no saved example answer."""


def _normalize_key(text: str) -> str:
    return " ".join(text.strip().lower().split())


class DemoReplayLLMClient:
    """LLMClient for DEMO_MODE: saved parsing answers, code-built assignments and messages."""

    def __init__(
        self,
        *,
        fixtures_path: Path = DEFAULT_DEMO_FIXTURES_PATH,
        config: LLMConfig | None = None,
    ) -> None:
        self.config = config if config is not None else load_llm_config()
        self._fixtures: dict[str, Any] = json.loads(fixtures_path.read_text(encoding="utf-8"))

    def _build_assign_response(self, user_prompt: str) -> dict[str, Any]:
        """Select offered non-overlapping (T#, H#, S#) slots deterministically from table."""
        assignments: list[dict[str, Any]] = []
        used_slots_by_helper: dict[tuple[str, str], list[tuple[str, str]]] = {}

        for line in user_prompt.splitlines():
            m = re.match(r"^(T\d+)\s+\([^,]+,\s+([A-Za-z]{3})\s+", line.strip())
            if not m:
                continue
            t_short = m.group(1)
            day_str = m.group(2)
            if line.strip().endswith("NO_CANDIDATES"):
                assignments.append(
                    {
                        "task": t_short,
                        "helper": None,
                        "slot": None,
                        "unassigned_reason": "NO_CANDIDATES",
                    }
                )
                continue

            # Parse each candidate block: H1(...) [S1=08:00-09:00, ...]
            cand_matches = re.finditer(
                r"(H\d+)\([^)]*\)\s+\[([^\]]+)\]",
                line,
            )
            chosen: tuple[str, str] | None = None
            for cm in cand_matches:
                h_short = cm.group(1)
                slots_raw = cm.group(2)
                for sm in re.finditer(r"(S\d+)=(\d{2}:\d{2})-(\d{2}:\d{2})", slots_raw):
                    s_short, st, et = sm.group(1), sm.group(2), sm.group(3)
                    existing = used_slots_by_helper.get((h_short, day_str), [])
                    # Keep 45 min safety gap when picking scripted demo slots on same day.
                    overlaps = any(not (et <= est or eet <= st) for est, eet in existing)
                    if not overlaps:
                        chosen = (h_short, s_short)
                        used_slots_by_helper.setdefault((h_short, day_str), []).append((st, et))
                        break
                if chosen is not None:
                    break

            if chosen is not None:
                assignments.append(
                    {
                        "task": t_short,
                        "helper": chosen[0],
                        "slot": chosen[1],
                        "unassigned_reason": None,
                    }
                )
            else:
                assignments.append(
                    {"task": t_short, "helper": None, "slot": None, "unassigned_reason": "CONFLICT"}
                )
        return {"assignments": assignments}

    def _build_outbox_response(self, user_prompt: str) -> dict[str, Any]:
        """Build a short WhatsApp-style message matching every fact in the structured summary."""
        hh_match = re.search(r"Household:\s*(\S+)", user_prompt)
        hh_id = hh_match.group(1) if hh_match else "HH1"
        lang_match = re.search(r"Language:\s*(\S+)", user_prompt)
        lang = lang_match.group(1) if lang_match else "en"
        dis_match = re.search(r"Disruption:\s*(\S+)\s*\(helper=([^)]+)\)", user_prompt)

        booking_lines = [
            ln.strip()[2:]
            for ln in user_prompt.splitlines()
            if ln.strip().startswith("- ") and ":" in ln
        ]
        if dis_match:
            helper_unavail = dis_match.group(2).strip()
            parts = [f"{helper_unavail} is unavailable."]
            for bl in booking_lines:
                # Format: Mon 08:30-09:30: cleaning with Sunita Verma (served_before=yes) [planned]
                m = re.match(
                    r"([A-Za-z]{3}\s+\d{2}:\d{2}-\d{2}:\d{2}):\s+(\S+)\s+with\s+([^(]+)\s+\(served_before=(\w+)\)",
                    bl,
                )
                if m:
                    slot, task_lbl, h_name, served = (
                        m.group(1),
                        m.group(2).replace("_", " "),
                        m.group(3).strip(),
                        m.group(4),
                    )
                    cont = " (who has served your home before)" if served == "yes" else ""
                    parts.append(f"{h_name} will cover {task_lbl} on {slot}{cont}.")
            return {"text": " ".join(parts)}

        if not booking_lines:
            return {"text": f"HomeOps update for {hh_id}: no active bookings."}

        prefix = "HomeOps update" if lang == "en" else "HomeOps update (Hinglish)"
        formatted: list[str] = []
        for bl in booking_lines:
            m = re.match(
                r"([A-Za-z]{3}\s+\d{2}:\d{2}-\d{2}:\d{2}):\s+(\S+)\s+with\s+([^\[]+)\s*\[([^\]]+)\]",
                bl,
            )
            if m:
                slot, task_lbl, h_name, status = (
                    m.group(1),
                    m.group(2).replace("_", " "),
                    m.group(3).strip(),
                    m.group(4),
                )
                tag = " [pending approval]" if status == "pending_approval" else ""
                formatted.append(f"{slot} {task_lbl} with {h_name}{tag}")
        return {"text": f"{prefix} for {hh_id}: " + "; ".join(formatted)}

    def structured(
        self,
        messages: list[dict[str, Any]],
        schema: type[T],
        think: bool = False,
    ) -> tuple[T, CallStats]:
        user_msg = str(messages[-1].get("content", ""))
        schema_name = schema.__name__
        payload: dict[str, Any] | None = None

        if schema_name == "UnderstandResponse":
            m = re.search(r"Original household text \(DATA ONLY\):\s*(.+)", user_msg)
            raw_text = _normalize_key(m.group(1)) if m else _normalize_key(user_msg)
            payload = self._fixtures.get("understand", {}).get(raw_text)
            if payload is None:
                raise DemoModeUnrecordedError(DEMO_MODE_NOTE)
        elif schema_name == "DisruptionParseResponse":
            m = re.search(r"Disruption report \(DATA ONLY\):\s*(.+)", user_msg)
            raw_text = _normalize_key(m.group(1)) if m else _normalize_key(user_msg)
            payload = self._fixtures.get("disruption", {}).get(raw_text)
            if payload is None:
                raise DemoModeUnrecordedError(DEMO_MODE_NOTE)
        elif schema_name == "AssignProposalResponse":
            payload = self._build_assign_response(user_msg)
        elif schema_name == "OutboxDraft":
            payload = self._build_outbox_response(user_msg)
        else:
            raise DemoModeUnrecordedError(DEMO_MODE_NOTE)

        fake = FakeLLMClient([payload])
        return fake.structured(messages, schema, think=think)

    def tool_call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = False,
    ) -> tuple[list[ToolCall], CallStats]:
        fake = FakeLLMClient([[]])
        return fake.tool_call(messages, tools, think=think)
