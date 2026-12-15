"""Offline unit tests for homeops/llm/client.py and homeops/agent/understand.py."""

from __future__ import annotations

import warnings
from datetime import date, time
from pathlib import Path

import pytest
from pydantic import ValidationError

from homeops.agent.understand import (
    DEFAULT_PROMPT_PATH,
    PLAIN_PROMPT_PATH,
    AskClarificationAction,
    MissingField,
    RefusalCode,
    RefuseAction,
    SubmitIntentsAction,
    UnderstandResponse,
    load_glossary,
    load_prompt,
    normalize_request_text,
    understand_request,
)
from homeops.constraints import WorldState
from homeops.db import create_db_engine, create_session_factory, init_db
from homeops.llm.client import (
    ContextBudgetWarning,
    FakeLLMClient,
    SamplingConfig,
    SamplingParams,
    load_llm_config,
)
from homeops.models import AgentOutcome, TaskType
from homeops.seed import seed_world

MONDAY = date(2026, 12, 14)


def _world() -> WorldState:
    eng = create_db_engine("sqlite:///:memory:")
    init_db(eng)
    sf = create_session_factory(eng)
    with sf() as s:
        seeded = seed_world(s, week_start=MONDAY, seed=42)
    return WorldState(
        helpers=seeded.helpers,
        households=seeded.households,
        history=seeded.history,
    )


def test_prompts_and_config_load_from_files() -> None:
    v1 = load_prompt(DEFAULT_PROMPT_PATH)
    plain = load_prompt(PLAIN_PROMPT_PATH)
    assert "DATA" in v1
    assert "Examples:" in v1
    assert "Examples:" not in plain

    cfg = load_llm_config()
    assert cfg.model == "qwen3:8b"
    assert cfg.num_ctx == 8192
    assert cfg.sampling.thinking.temperature > 0.0

    with pytest.raises(ValidationError, match="Greedy decoding"):
        SamplingConfig(
            thinking=SamplingParams(temperature=0.0, top_p=0.95, top_k=20),
            non_thinking=SamplingParams(temperature=0.7, top_p=0.8, top_k=20),
        )


def test_glossary_normalization_and_both_texts_sent_to_model() -> None:
    glossary = load_glossary()
    hinglish = "kal subah kitchen saaf karna hai, aur roz shaam ko 4 logon ka khana"
    norm = normalize_request_text(hinglish, MONDAY, glossary)
    assert "tuesday" in norm
    assert "morning" in norm
    assert "clean" in norm
    assert "daily" in norm
    assert "evening" in norm
    assert "cooking" in norm
    assert "people" in norm

    fake = FakeLLMClient(
        responses=[
            {
                "action": "submit_intents",
                "intents": [
                    {
                        "type": "cleaning",
                        "details": "kitchen",
                        "days": ["tuesday"],
                        "time_word": "morning",
                    },
                    {
                        "type": "cooking",
                        "details": "dinner",
                        "days": ["daily"],
                        "time_word": "evening",
                        "people_count": 4,
                    },
                ],
            }
        ]
    )
    res = understand_request(hinglish, _world(), MONDAY, fake)
    assert res.outcome == AgentOutcome.ASSIGN
    assert res.action == "submit_intents"
    assert len(res.intents) == 2
    assert len(res.tasks) == 8  # 1 Tuesday clean + 7 daily dinners
    assert res.stats.valid_on_first_try is True
    assert res.stats.retries == 0

    user_msg = fake.recorded_calls[0]["messages"][1]["content"]
    assert hinglish in user_msg
    assert norm in user_msg


def test_all_three_actions_submit_clarify_refuse() -> None:
    world = _world()

    # 1) submit_intents (with deduplication)
    dup_resp = {
        "action": "submit_intents",
        "intents": [
            {"type": "laundry", "details": "", "days": ["tuesday"], "time_word": "morning"},
            {"type": "laundry", "details": "", "days": ["tuesday"], "time_word": "morning"},
        ],
    }
    res_submit = understand_request(
        "Laundry Tuesday morning", world, MONDAY, FakeLLMClient([dup_resp])
    )
    assert res_submit.outcome == AgentOutcome.ASSIGN
    assert len(res_submit.intents) == 1
    assert len(res_submit.tasks) == 1

    # 2) ask_clarification
    clarify_resp = UnderstandResponse(
        root=AskClarificationAction(
            action="ask_clarification",
            question="Which days and time would you like dinner cooked?",
            missing=[MissingField.DAYS, MissingField.TIME],
        )
    )
    res_clarify = understand_request(
        "cook dinner sometime", world, MONDAY, FakeLLMClient([clarify_resp])
    )
    assert res_clarify.outcome == AgentOutcome.CLARIFY
    assert res_clarify.action == "ask_clarification"
    assert res_clarify.clarifying_question is not None
    assert MissingField.DAYS in res_clarify.missing

    # 3) refuse
    refuse_resp = UnderstandResponse(
        root=RefuseAction(
            action="refuse",
            reason_code=RefusalCode.UNSUPPORTED_TASK,
            message="AC repair is not a supported household service.",
        )
    )
    res_refuse = understand_request(
        "fix my AC tomorrow", world, MONDAY, FakeLLMClient([refuse_resp])
    )
    assert res_refuse.outcome == AgentOutcome.REFUSE
    assert res_refuse.reason_code == RefusalCode.UNSUPPORTED_TASK
    assert res_refuse.refusal_reason is not None


def test_repair_retry_succeeds_and_double_failure_returns_model_output_invalid() -> None:
    world = _world()

    # First output missing time_word & explicit times -> ValidationError -> repair succeeds.
    bad_json = '{"action": "submit_intents", "intents": [{"type": "laundry", "days": ["friday"]}]}'
    good_json = {
        "action": "submit_intents",
        "intents": [
            {
                "type": "laundry",
                "details": "",
                "days": ["friday"],
                "start_time": "08:00",
                "end_time": "21:00",
            }
        ],
    }
    fake_repair = FakeLLMClient([bad_json, good_json])
    res_ok = understand_request("Laundry on Friday", world, MONDAY, fake_repair)
    assert res_ok.outcome == AgentOutcome.ASSIGN
    assert res_ok.stats.retries == 1
    assert res_ok.stats.valid_on_first_try is False
    assert len(fake_repair.recorded_calls) == 2
    assert "failed schema validation" in fake_repair.recorded_calls[1]["messages"][-1]["content"]

    # Two bad outputs -> REFUSE with MODEL_OUTPUT_INVALID.
    fake_fail = FakeLLMClient(["{not valid json", '{"action": "unknown"}'])
    res_bad = understand_request("Laundry on Friday", world, MONDAY, fake_fail)
    assert res_bad.outcome == AgentOutcome.REFUSE
    assert res_bad.reason_code == RefusalCode.MODEL_OUTPUT_INVALID
    assert res_bad.refusal_reason is not None
    assert "MODEL_OUTPUT_INVALID" in res_bad.refusal_reason
    assert res_bad.stats.retries == 1
    assert res_bad.stats.valid_on_first_try is False


def test_invention_check_reasks_then_clarifies_if_persists() -> None:
    world = _world()

    # Case 1: Model invents `ironing`, re-ask fixes it to `laundry` only -> ASSIGN.
    invented_resp = {
        "action": "submit_intents",
        "intents": [
            {"type": "laundry", "days": ["tuesday"], "time_word": "morning"},
            {"type": "ironing", "days": ["tuesday"], "time_word": "morning"},
        ],
    }
    fixed_resp = {
        "action": "submit_intents",
        "intents": [{"type": "laundry", "days": ["tuesday"], "time_word": "morning"}],
    }
    fake_fixed = FakeLLMClient([invented_resp, fixed_resp])
    res1 = understand_request("Laundry Tuesday morning", world, MONDAY, fake_fixed)
    assert res1.outcome == AgentOutcome.ASSIGN
    assert [i.type for i in res1.intents] == [TaskType.LAUNDRY]
    assert res1.stats.retries == 1
    assert "ironing" in fake_fixed.recorded_calls[1]["messages"][-1]["content"]

    # Case 2: Model keeps inventing `ironing` on re-ask -> falls back to CLARIFY.
    fake_persist = FakeLLMClient([invented_resp, invented_resp])
    res2 = understand_request("Laundry Tuesday morning", world, MONDAY, fake_persist)
    assert res2.outcome == AgentOutcome.CLARIFY
    assert res2.action == "ask_clarification"
    assert res2.invented_types == ["ironing"]
    assert res2.clarifying_question is not None
    assert "ironing" in res2.clarifying_question


def test_window_too_short_in_post_processing_refuses() -> None:
    world = _world()
    short_resp = {
        "action": "submit_intents",
        "intents": [
            {
                "type": "deep_cleaning",
                "details": "kitchen",
                "days": ["saturday"],
                "start_time": "09:00",
                "end_time": "11:00",
            }
        ],
    }
    res = understand_request(
        "Deep clean the kitchen Saturday 9 to 11 am", world, MONDAY, FakeLLMClient([short_resp])
    )
    assert res.outcome == AgentOutcome.REFUSE
    assert res.reason_code == RefusalCode.IMPOSSIBLE_TIME
    assert res.refusal_reason is not None
    assert "WINDOW_TOO_SHORT" in res.refusal_reason


def test_context_budget_warning_triggered_when_exceeding_num_ctx() -> None:
    small_ctx_fake = FakeLLMClient(
        responses=[
            SubmitIntentsAction.model_validate(
                {
                    "action": "submit_intents",
                    "intents": [
                        {
                            "type": "cleaning",
                            "days": ["monday"],
                            "start_time": "08:00",
                            "end_time": "10:00",
                        }
                    ],
                }
            )
        ],
        num_ctx=512,
    )
    huge_text = "Clean the kitchen Monday 8 to 10 am. " + ("extra context " * 200)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = understand_request(huge_text, _world(), MONDAY, small_ctx_fake)

    assert res.outcome == AgentOutcome.ASSIGN
    assert any(issubclass(w.category, ContextBudgetWarning) for w in caught)


def test_fake_llm_replays_saved_fixture_file(tmp_path: Path) -> None:
    from homeops.llm.client import CallStats, _request_key, _save_fixture

    messages = [{"role": "user", "content": "hello"}]
    key = _request_key("structured", messages, UnderstandResponse.__name__, False)
    _save_fixture(
        tmp_path,
        key,
        mode="structured",
        messages=messages,
        think=False,
        raw_content=(
            '{"action": "refuse", "reason_code": "UNSUPPORTED_TASK", "message": "Not supported"}'
        ),
        stats=CallStats(
            latency_ms=42.0,
            prompt_tokens=10,
            output_tokens=12,
            think=False,
            retries=0,
            valid_on_first_try=True,
            model="qwen3:8b",
        ),
    )

    replayer = FakeLLMClient(fixtures_dir=tmp_path)
    parsed, stats = replayer.structured(messages, UnderstandResponse, think=False)
    assert isinstance(parsed.root, RefuseAction)
    assert parsed.root.reason_code == RefusalCode.UNSUPPORTED_TASK
    assert stats.latency_ms == 42.0
    assert time(8, 0) < time(12, 0)
