"""Local LLM client abstraction (Ollama default, OpenAI-compat optional, Fake for tests).

All LLM access in HomeOps goes through this module. Configuration lives in
config/llm.yaml; unit tests use FakeLLMClient and never require Ollama.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time as time_mod
import warnings
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

import httpx
import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

DEFAULT_LLM_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "llm.yaml"
DEFAULT_FIXTURES_DIR = Path(__file__).resolve().parent.parent.parent / "tests" / "fixtures" / "llm"


class ContextBudgetWarning(UserWarning):
    """Emitted when estimated prompt + schema tokens may exceed num_ctx."""


class SamplingParams(BaseModel):
    """Sampling hyperparameters for one inference mode."""

    temperature: float = Field(ge=0.0, le=2.0)
    top_p: float = Field(gt=0.0, le=1.0)
    top_k: int = Field(ge=0)
    min_p: float = Field(default=0.0, ge=0.0, le=1.0)


class SamplingConfig(BaseModel):
    """Sampling presets for thinking and non-thinking modes."""

    thinking: SamplingParams
    non_thinking: SamplingParams

    @model_validator(mode="after")
    def _no_greedy_thinking(self) -> SamplingConfig:
        if self.thinking.temperature <= 0.0:
            raise ValueError("Greedy decoding (temperature=0) is forbidden with thinking on")
        return self


class StepConfig(BaseModel):
    """Per-step LLM mode settings."""

    think: bool = False


class LLMConfig(BaseModel):
    """Validated runtime configuration loaded from config/llm.yaml."""

    model: str = Field(min_length=1)
    model_q8: str | None = None
    base_url: str = Field(min_length=1)
    num_ctx: int = Field(default=8192, ge=512)
    timeout_seconds: float = Field(default=120.0, gt=0.0)
    max_retries: int = Field(default=1, ge=0, le=5)
    keep_alive: str = "15m"
    context_warn_threshold: float = Field(default=0.85, gt=0.0, le=1.0)
    tool_mode: Literal["prefetch", "native"] = "prefetch"
    sampling: SamplingConfig
    steps: dict[str, StepConfig] = Field(default_factory=dict)

    def sampling_for(self, think: bool) -> SamplingParams:
        return self.sampling.thinking if think else self.sampling.non_thinking

    def step_think(self, step_name: str, default: bool = False) -> bool:
        step = self.steps.get(step_name)
        return step.think if step is not None else default


def load_llm_config(path: Path = DEFAULT_LLM_CONFIG_PATH) -> LLMConfig:
    """Load LLM configuration from YAML, honoring OLLAMA_BASE_URL env override."""
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg = LLMConfig.model_validate(raw)
    env_url = os.environ.get("OLLAMA_BASE_URL")
    if env_url:
        cfg = cfg.model_copy(update={"base_url": env_url})
    return cfg


class CallStats(BaseModel):
    """Measured telemetry recorded for every LLM call."""

    latency_ms: float = Field(ge=0.0)
    prompt_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    think: bool
    retries: int = Field(default=0, ge=0)
    valid_on_first_try: bool = True
    model: str = ""


class ToolCall(BaseModel):
    """A single native tool call returned by an LLM."""

    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class StructuredOutputError(ValueError):
    """Raised when an LLM response fails JSON parsing or Pydantic schema validation."""

    def __init__(self, raw_content: str, validation_error: str, stats: CallStats) -> None:
        self.raw_content = raw_content
        self.validation_error = validation_error
        self.stats = stats
        super().__init__(validation_error)


def estimate_tokens(
    messages: Sequence[dict[str, Any]],
    extra_payload: Any | None = None,
) -> int:
    """Conservatively estimate token count for prompt messages plus JSON schema/tools."""
    chars = 0
    for msg in messages:
        chars += len(str(msg.get("role", ""))) + len(str(msg.get("content", ""))) + 16
        if "tool_calls" in msg:
            chars += len(json.dumps(msg["tool_calls"], separators=(",", ":")))
    if extra_payload is not None:
        chars += len(json.dumps(extra_payload, separators=(",", ":")))
    # Conservative ~3.5 chars per token so warnings trigger before silent truncation.
    return max(1, int(chars / 3.5) + 1)


def warn_if_context_exceeded(
    messages: Sequence[dict[str, Any]],
    extra_payload: Any | None,
    *,
    num_ctx: int,
    warn_threshold: float = 0.85,
) -> int:
    """Estimate tokens and emit ContextBudgetWarning if prompt + schema may overflow num_ctx."""
    estimated = estimate_tokens(messages, extra_payload)
    limit = int(num_ctx * warn_threshold)
    if estimated >= limit:
        msg = (
            f"Estimated prompt+schema size ({estimated} tokens) approaches or exceeds "
            f"num_ctx={num_ctx} (warn threshold={limit} tokens); Ollama may truncate input."
        )
        logger.warning(msg)
        warnings.warn(msg, ContextBudgetWarning, stacklevel=3)
    return estimated


def _request_key(
    mode: str,
    messages: Sequence[dict[str, Any]],
    extra_name: str,
    think: bool,
) -> str:
    payload = json.dumps(
        {"mode": mode, "messages": list(messages), "extra": extra_name, "think": think},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _save_fixture(
    fixtures_dir: Path,
    key: str,
    *,
    mode: str,
    messages: Sequence[dict[str, Any]],
    think: bool,
    raw_content: str | None = None,
    tool_calls: list[ToolCall] | None = None,
    stats: CallStats,
) -> None:
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "key": key,
        "mode": mode,
        "think": think,
        "messages": list(messages),
        "raw_content": raw_content,
        "tool_calls": [tc.model_dump() for tc in tool_calls] if tool_calls is not None else None,
        "stats": stats.model_dump(),
    }
    (fixtures_dir / f"{key}.json").write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _parse_tool_arguments(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        parsed = json.loads(raw_args)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"Tool arguments must be a JSON object, got {type(raw_args).__name__}")


@runtime_checkable
class LLMClient(Protocol):
    """Protocol implemented by all HomeOps LLM backends."""

    def structured(
        self,
        messages: list[dict[str, Any]],
        schema: type[T],
        think: bool = False,
    ) -> tuple[T, CallStats]:
        """Request JSON-schema-constrained output and validate with Pydantic."""
        ...

    def tool_call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = False,
    ) -> tuple[list[ToolCall], CallStats]:
        """Request native tool calls (kept for L0 baseline comparison)."""
        ...


class OllamaClient:
    """Default local LLM client calling Ollama's /api/chat endpoint."""

    def __init__(
        self,
        config: LLMConfig | None = None,
        *,
        model_override: str | None = None,
        record: bool | None = None,
        fixtures_dir: Path = DEFAULT_FIXTURES_DIR,
    ) -> None:
        self.config = config if config is not None else load_llm_config()
        self.model = model_override or self.config.model
        self.record = (os.environ.get("RECORD") == "1") if record is None else record
        self.fixtures_dir = fixtures_dir
        self._http = httpx.Client(
            base_url=self.config.base_url.rstrip("/"),
            timeout=self.config.timeout_seconds,
        )

    def close(self) -> None:
        self._http.close()

    def _build_options(self, think: bool) -> dict[str, Any]:
        sp = self.config.sampling_for(think)
        return {
            "num_ctx": self.config.num_ctx,
            "temperature": sp.temperature,
            "top_p": sp.top_p,
            "top_k": sp.top_k,
            "min_p": sp.min_p,
        }

    def structured(
        self,
        messages: list[dict[str, Any]],
        schema: type[T],
        think: bool = False,
    ) -> tuple[T, CallStats]:
        json_schema = schema.model_json_schema()
        warn_if_context_exceeded(
            messages,
            json_schema,
            num_ctx=self.config.num_ctx,
            warn_threshold=self.config.context_warn_threshold,
        )
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": think,
            "keep_alive": self.config.keep_alive,
            "format": json_schema,
            "options": self._build_options(think),
        }
        t0 = time_mod.perf_counter()
        resp = self._http.post("/api/chat", json=payload)
        resp.raise_for_status()
        latency_ms = (time_mod.perf_counter() - t0) * 1000.0
        data: dict[str, Any] = resp.json()

        raw_content = str(data.get("message", {}).get("content", ""))
        stats = CallStats(
            latency_ms=round(latency_ms, 2),
            prompt_tokens=int(data.get("prompt_eval_count", 0)),
            output_tokens=int(data.get("eval_count", 0)),
            think=think,
            retries=0,
            valid_on_first_try=True,
            model=self.model,
        )
        if self.record:
            key = _request_key("structured", messages, schema.__name__, think)
            _save_fixture(
                self.fixtures_dir,
                key,
                mode="structured",
                messages=messages,
                think=think,
                raw_content=raw_content,
                stats=stats,
            )

        try:
            validated = schema.model_validate_json(raw_content)
        except (ValidationError, ValueError) as exc:
            bad_stats = stats.model_copy(update={"valid_on_first_try": False})
            raise StructuredOutputError(raw_content, str(exc), bad_stats) from exc
        return validated, stats

    def tool_call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = False,
    ) -> tuple[list[ToolCall], CallStats]:
        warn_if_context_exceeded(
            messages,
            tools,
            num_ctx=self.config.num_ctx,
            warn_threshold=self.config.context_warn_threshold,
        )
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": think,
            "keep_alive": self.config.keep_alive,
            "tools": tools,
            "options": self._build_options(think),
        }
        t0 = time_mod.perf_counter()
        resp = self._http.post("/api/chat", json=payload)
        resp.raise_for_status()
        latency_ms = (time_mod.perf_counter() - t0) * 1000.0
        data: dict[str, Any] = resp.json()

        raw_calls = data.get("message", {}).get("tool_calls") or []
        parsed_calls: list[ToolCall] = []
        valid = True
        for item in raw_calls:
            fn = item.get("function", {})
            name = fn.get("name")
            if not name:
                valid = False
                continue
            try:
                args = _parse_tool_arguments(fn.get("arguments", {}))
                parsed_calls.append(ToolCall(name=str(name), arguments=args))
            except (ValueError, json.JSONDecodeError):
                valid = False

        stats = CallStats(
            latency_ms=round(latency_ms, 2),
            prompt_tokens=int(data.get("prompt_eval_count", 0)),
            output_tokens=int(data.get("eval_count", 0)),
            think=think,
            retries=0,
            valid_on_first_try=valid and len(parsed_calls) > 0,
            model=self.model,
        )
        if self.record:
            key = _request_key("tool_call", messages, str(len(tools)), think)
            _save_fixture(
                self.fixtures_dir,
                key,
                mode="tool_call",
                messages=messages,
                think=think,
                tool_calls=parsed_calls,
                stats=stats,
            )
        return parsed_calls, stats


class OpenAICompatClient:
    """Optional OpenAI-compatible client (comparison runs only)."""

    def __init__(
        self,
        config: LLMConfig | None = None,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model_override: str | None = None,
    ) -> None:
        self.config = config if config is not None else load_llm_config()
        self.model = model_override or self.config.model
        resolved_base = (base_url or self.config.base_url).rstrip("/")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = httpx.Client(
            base_url=resolved_base,
            headers=headers,
            timeout=self.config.timeout_seconds,
        )

    def structured(
        self,
        messages: list[dict[str, Any]],
        schema: type[T],
        think: bool = False,
    ) -> tuple[T, CallStats]:
        json_schema = schema.model_json_schema()
        warn_if_context_exceeded(
            messages,
            json_schema,
            num_ctx=self.config.num_ctx,
            warn_threshold=self.config.context_warn_threshold,
        )
        sp = self.config.sampling_for(think)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": sp.temperature,
            "top_p": sp.top_p,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema.__name__, "schema": json_schema},
            },
        }
        t0 = time_mod.perf_counter()
        resp = self._http.post("/v1/chat/completions", json=payload)
        resp.raise_for_status()
        latency_ms = (time_mod.perf_counter() - t0) * 1000.0
        data: dict[str, Any] = resp.json()

        usage = data.get("usage", {})
        raw_content = str(data["choices"][0]["message"].get("content", ""))
        stats = CallStats(
            latency_ms=round(latency_ms, 2),
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
            think=think,
            retries=0,
            valid_on_first_try=True,
            model=self.model,
        )
        try:
            validated = schema.model_validate_json(raw_content)
        except (ValidationError, ValueError) as exc:
            bad_stats = stats.model_copy(update={"valid_on_first_try": False})
            raise StructuredOutputError(raw_content, str(exc), bad_stats) from exc
        return validated, stats

    def tool_call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = False,
    ) -> tuple[list[ToolCall], CallStats]:
        warn_if_context_exceeded(
            messages,
            tools,
            num_ctx=self.config.num_ctx,
            warn_threshold=self.config.context_warn_threshold,
        )
        sp = self.config.sampling_for(think)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": sp.temperature,
            "top_p": sp.top_p,
            "tools": tools,
        }
        t0 = time_mod.perf_counter()
        resp = self._http.post("/v1/chat/completions", json=payload)
        resp.raise_for_status()
        latency_ms = (time_mod.perf_counter() - t0) * 1000.0
        data: dict[str, Any] = resp.json()

        usage = data.get("usage", {})
        raw_calls = data["choices"][0]["message"].get("tool_calls") or []
        calls: list[ToolCall] = []
        for item in raw_calls:
            fn = item.get("function", {})
            calls.append(
                ToolCall(
                    name=str(fn["name"]),
                    arguments=_parse_tool_arguments(fn.get("arguments", {})),
                )
            )
        stats = CallStats(
            latency_ms=round(latency_ms, 2),
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
            think=think,
            retries=0,
            valid_on_first_try=len(calls) > 0,
            model=self.model,
        )
        return calls, stats


class FakeLLMClient:
    """Offline test double that replays scripted responses or fixtures from tests/fixtures/llm/."""

    def __init__(
        self,
        responses: Sequence[str | dict[str, Any] | BaseModel | list[ToolCall]] = (),
        *,
        fixtures_dir: Path | None = None,
        num_ctx: int = 8192,
        context_warn_threshold: float = 0.85,
    ) -> None:
        self._responses = list(responses)
        self._cursor = 0
        self.fixtures_dir = fixtures_dir
        self.num_ctx = num_ctx
        self.context_warn_threshold = context_warn_threshold
        self.recorded_calls: list[dict[str, Any]] = []

    def _next_raw(
        self,
        mode: str,
        messages: list[dict[str, Any]],
        extra_name: str,
        think: bool,
    ) -> tuple[Any, CallStats]:
        if self._cursor < len(self._responses):
            item = self._responses[self._cursor]
            self._cursor += 1
            prompt_tok = estimate_tokens(messages)
            stats = CallStats(
                latency_ms=1.0,
                prompt_tokens=prompt_tok,
                output_tokens=32,
                think=think,
                retries=0,
                valid_on_first_try=True,
                model="fake-qwen3:8b",
            )
            return item, stats

        if self.fixtures_dir is not None:
            key = _request_key(mode, messages, extra_name, think)
            fixture_path = self.fixtures_dir / f"{key}.json"
            if fixture_path.exists():
                rec = json.loads(fixture_path.read_text(encoding="utf-8"))
                stats = CallStats.model_validate(rec["stats"])
                if mode == "structured":
                    return rec["raw_content"], stats
                return [ToolCall.model_validate(tc) for tc in rec.get("tool_calls") or []], stats
            raise FileNotFoundError(f"No recorded LLM fixture found at {fixture_path}")

        raise RuntimeError("FakeLLMClient ran out of scripted responses")

    def structured(
        self,
        messages: list[dict[str, Any]],
        schema: type[T],
        think: bool = False,
    ) -> tuple[T, CallStats]:
        json_schema = schema.model_json_schema()
        warn_if_context_exceeded(
            messages,
            json_schema,
            num_ctx=self.num_ctx,
            warn_threshold=self.context_warn_threshold,
        )
        self.recorded_calls.append(
            {
                "mode": "structured",
                "messages": list(messages),
                "schema": schema.__name__,
                "think": think,
            }
        )
        raw, stats = self._next_raw("structured", messages, schema.__name__, think)
        if isinstance(raw, BaseModel):
            raw_json = raw.model_dump_json()
        elif isinstance(raw, dict):
            raw_json = json.dumps(raw)
        else:
            raw_json = str(raw)

        try:
            validated = schema.model_validate_json(raw_json)
        except (ValidationError, ValueError) as exc:
            bad_stats = stats.model_copy(update={"valid_on_first_try": False})
            raise StructuredOutputError(raw_json, str(exc), bad_stats) from exc
        return validated, stats

    def tool_call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = False,
    ) -> tuple[list[ToolCall], CallStats]:
        warn_if_context_exceeded(
            messages,
            tools,
            num_ctx=self.num_ctx,
            warn_threshold=self.context_warn_threshold,
        )
        self.recorded_calls.append(
            {"mode": "tool_call", "messages": list(messages), "tools": len(tools), "think": think}
        )
        raw, stats = self._next_raw("tool_call", messages, str(len(tools)), think)
        if isinstance(raw, list):
            return raw, stats
        raise TypeError(f"FakeLLMClient tool_call expects list[ToolCall], got {type(raw).__name__}")
