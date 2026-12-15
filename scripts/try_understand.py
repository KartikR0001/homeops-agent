"""CLI helper to test understand_request() against local Ollama Qwen3 8B."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from homeops.agent.understand import understand_request
from homeops.constraints import WorldState
from homeops.db import create_db_engine, create_session_factory, init_db
from homeops.llm.client import OllamaClient, load_llm_config
from homeops.seed import seed_world


def _seeded_world(week_start: date) -> WorldState:
    eng = create_db_engine("sqlite:///:memory:")
    init_db(eng)
    sf = create_session_factory(eng)
    with sf() as s:
        seeded = seed_world(s, week_start=week_start, seed=42)
    return WorldState(
        helpers=seeded.helpers,
        households=seeded.households,
        history=seeded.history,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run HomeOps request understanding on a string.")
    parser.add_argument("request", type=str, help="Household request in English or Hinglish")
    parser.add_argument(
        "--reference-date",
        type=str,
        default="2026-12-14",
        help="Reference date ISO (default 2026-12-14 Monday)",
    )
    parser.add_argument("--think", action="store_true", help="Force thinking mode on")
    parser.add_argument("--no-think", action="store_true", help="Force thinking mode off")
    parser.add_argument("--model", type=str, default=None, help="Override Ollama model tag")
    args = parser.parse_args()

    ref_date = date.fromisoformat(args.reference_date)
    cfg = load_llm_config()
    think_flag: bool | None = None
    if args.think:
        think_flag = True
    elif args.no_think:
        think_flag = False

    client = OllamaClient(config=cfg, model_override=args.model)
    try:
        world = _seeded_world(ref_date)
        res = understand_request(args.request, world, ref_date, client, think=think_flag)
    finally:
        client.close()

    print(f"Original text  : {res.original_text}")
    print(f"Normalized text: {res.normalized_text}")
    print(f"Action         : {res.action} (outcome={res.outcome.value})")
    if res.action == "submit_intents":
        intents_json = json.dumps(
            [i.model_dump(mode="json", exclude_none=True) for i in res.intents],
            indent=2,
        )
        print(f"Intents ({len(res.intents)})    :\n{intents_json}")
        print(f"Expanded tasks : {len(res.tasks)}")
    elif res.action == "ask_clarification":
        print(f"Question       : {res.clarifying_question}")
        print(f"Missing        : {[m.value for m in res.missing]}")
    else:
        print(f"Refusal code   : {res.reason_code.value if res.reason_code else None}")
        print(f"Refusal reason : {res.refusal_reason}")
    print(
        f"Stats          : latency={res.stats.latency_ms:.1f}ms | "
        f"prompt_tokens={res.stats.prompt_tokens} | "
        f"output_tokens={res.stats.output_tokens} | "
        f"retries={res.stats.retries} | "
        f"valid_1st_try={res.stats.valid_on_first_try} | "
        f"think={res.stats.think} | "
        f"model={res.stats.model}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
