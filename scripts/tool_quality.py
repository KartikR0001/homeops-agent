"""Tool-calling quality ladder benchmark for Qwen3 8B on HomeOps understanding probes.

Runs evals/probes/understand.jsonl across levels L0..L5 (and L6 if qwen3:8b-q8_0 is
installed locally), 3 runs per level, and writes evals/results/ladder.json & ladder.md.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import statistics
import sys
from datetime import date, time
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from homeops.agent.understand import (
    DEFAULT_PROMPT_PATH,
    PLAIN_PROMPT_PATH,
    UnderstandResult,
    find_invented_task_types,
    load_glossary,
    understand_request,
)
from homeops.constraints import WorldState
from homeops.db import create_db_engine, create_session_factory, init_db
from homeops.llm.client import OllamaClient, load_llm_config
from homeops.models import TaskType
from homeops.seed import seed_world
from homeops.time_rules import TaskIntent, _resolve_day_offsets

REPO_ROOT = Path(__file__).resolve().parent.parent
PROBES_PATH = REPO_ROOT / "evals" / "probes" / "understand.jsonl"
RESULTS_DIR = REPO_ROOT / "evals" / "results"


class ExpectedIntent(BaseModel):
    type: TaskType
    days: list[str]
    time_word: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    people_count: int | None = None


class Probe(BaseModel):
    id: str
    category: str
    text: str
    reference_date: date
    expected_action: str
    expected_intents: list[ExpectedIntent] = Field(default_factory=list)
    expected_reason_code: str | None = None


class LevelConfig(BaseModel):
    level: str
    description: str
    use_structured: bool
    use_glossary: bool
    use_few_shot: bool
    enable_repair: bool
    enable_invention_check: bool
    think: bool
    use_q8: bool = False


LADDER_LEVELS: list[LevelConfig] = [
    LevelConfig(
        level="L0",
        description="Native tool calling, plain prompt",
        use_structured=False,
        use_glossary=False,
        use_few_shot=False,
        enable_repair=False,
        enable_invention_check=False,
        think=False,
    ),
    LevelConfig(
        level="L1",
        description="+ JSON-schema constrained structured call",
        use_structured=True,
        use_glossary=False,
        use_few_shot=False,
        enable_repair=False,
        enable_invention_check=False,
        think=False,
    ),
    LevelConfig(
        level="L2",
        description="+ Hinglish glossary pre-processing",
        use_structured=True,
        use_glossary=True,
        use_few_shot=False,
        enable_repair=False,
        enable_invention_check=False,
        think=False,
    ),
    LevelConfig(
        level="L3",
        description="+ Few-shot examples (understand_v1.md)",
        use_structured=True,
        use_glossary=True,
        use_few_shot=True,
        enable_repair=False,
        enable_invention_check=False,
        think=False,
    ),
    LevelConfig(
        level="L4",
        description="+ Repair retry and invention check",
        use_structured=True,
        use_glossary=True,
        use_few_shot=True,
        enable_repair=True,
        enable_invention_check=True,
        think=False,
    ),
    LevelConfig(
        level="L5",
        description="+ Thinking mode on",
        use_structured=True,
        use_glossary=True,
        use_few_shot=True,
        enable_repair=True,
        enable_invention_check=True,
        think=True,
    ),
    LevelConfig(
        level="L6",
        description="8-bit quantization (qwen3:8b-q8_0, L4 pipeline)",
        use_structured=True,
        use_glossary=True,
        use_few_shot=True,
        enable_repair=True,
        enable_invention_check=True,
        think=False,
        use_q8=True,
    ),
]


def _load_probes(path: Path = PROBES_PATH) -> list[Probe]:
    probes: list[Probe] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            probes.append(Probe.model_validate_json(stripped))
    return probes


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


def _ollama_has_model(base_url: str, model_tag: str) -> bool:
    try:
        resp = httpx.get(f"{base_url.rstrip('/')}/api/tags", timeout=5.0)
        resp.raise_for_status()
        names = {m.get("name", "") for m in resp.json().get("models", [])}
        return model_tag in names
    except Exception:
        return False


def _intent_matches(pred: TaskIntent, exp: ExpectedIntent) -> bool:
    if pred.type != exp.type:
        return False
    pred_days = _resolve_day_offsets(pred.days)
    exp_days = _resolve_day_offsets(exp.days)
    if pred_days != exp_days:
        return False
    if exp.time_word is not None and (
        pred.time_word is None or pred.time_word.value != exp.time_word
    ):
        return False
    if exp.start_time is not None and exp.end_time is not None:
        exp_st = time.fromisoformat(exp.start_time)
        exp_et = time.fromisoformat(exp.end_time)
        if pred.start_time != exp_st or pred.end_time != exp_et:
            return False
    return not (exp.people_count is not None and pred.people_count != exp.people_count)


def _compute_intent_f1(predicted: list[TaskIntent], expected: list[ExpectedIntent]) -> float:
    if not expected and not predicted:
        return 1.0
    if not expected or not predicted:
        return 0.0
    used_pred: set[int] = set()
    tp = 0
    for exp in expected:
        for idx, pred in enumerate(predicted):
            if idx not in used_pred and _intent_matches(pred, exp):
                used_pred.add(idx)
                tp += 1
                break
    precision = tp / len(predicted)
    recall = tp / len(expected)
    if precision + recall == 0.0:
        return 0.0
    return 2.0 * precision * recall / (precision + recall)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return ordered[lo] + frac * (ordered[hi] - ordered[lo])


def _mean_spread(vals: list[float]) -> dict[str, float]:
    return {
        "mean": round(statistics.mean(vals), 4),
        "min": round(min(vals), 4),
        "max": round(max(vals), 4),
        "std": round(statistics.pstdev(vals), 4),
    }


def _evaluate_run(
    level: LevelConfig,
    probes: list[Probe],
    world: WorldState,
    client: OllamaClient,
) -> dict[str, Any]:
    glossary = load_glossary()
    prompt_path = DEFAULT_PROMPT_PATH if level.use_few_shot else PLAIN_PROMPT_PATH

    valid_first = 0
    correct_action = 0
    invented_count = 0
    intent_f1s: list[float] = []
    latencies: list[float] = []
    probe_records: list[dict[str, Any]] = []

    for probe in probes:
        res: UnderstandResult = understand_request(
            probe.text,
            world,
            probe.reference_date,
            client,
            glossary=glossary,
            prompt_path=prompt_path,
            think=level.think,
            use_glossary=level.use_glossary,
            use_structured=level.use_structured,
            enable_repair=level.enable_repair,
            enable_invention_check=level.enable_invention_check,
        )
        latencies.append(res.stats.latency_ms)
        if res.stats.valid_on_first_try:
            valid_first += 1
        action_ok = res.action == probe.expected_action
        if action_ok:
            correct_action += 1

        # Measure invented task types against the glossary evidence list on final intents.
        ungrounded = find_invented_task_types(
            res.intents, res.original_text, res.normalized_text, glossary
        )
        has_invention = bool(ungrounded) or bool(res.invented_types)
        if has_invention:
            invented_count += 1

        f1: float | None = None
        if probe.expected_action == "submit_intents":
            f1 = _compute_intent_f1(
                res.intents if res.action == "submit_intents" else [],
                probe.expected_intents,
            )
            intent_f1s.append(f1)

        probe_records.append(
            {
                "id": probe.id,
                "category": probe.category,
                "expected_action": probe.expected_action,
                "actual_action": res.action,
                "action_ok": action_ok,
                "valid_on_first_try": res.stats.valid_on_first_try,
                "retries": res.stats.retries,
                "intent_f1": round(f1, 4) if f1 is not None else None,
                "invented": has_invention,
                "latency_ms": res.stats.latency_ms,
                "prompt_tokens": res.stats.prompt_tokens,
                "output_tokens": res.stats.output_tokens,
            }
        )

    n = len(probes)
    return {
        "valid_first_try": valid_first / n,
        "correct_action": correct_action / n,
        "intent_f1": statistics.mean(intent_f1s) if intent_f1s else 0.0,
        "invented_detail_rate": invented_count / n,
        "p50_latency_ms": _percentile(latencies, 50.0),
        "p95_latency_ms": _percentile(latencies, 95.0),
        "probes": probe_records,
    }


def _fmt_pct(stat: dict[str, float]) -> str:
    return f"{stat['mean'] * 100:.1f}% ({stat['min'] * 100:.0f}–{stat['max'] * 100:.0f}%)"


def _fmt_ms(stat: dict[str, float]) -> str:
    return f"{stat['mean']:.0f} ({stat['min']:.0f}–{stat['max']:.0f})"


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Tool-Calling Quality Ladder (`qwen3:8b`)",
        "",
        f"- Probes: {report['probe_count']} (`evals/probes/understand.jsonl`)",
        f"- Runs per level: {report['runs_per_level']} (values shown as mean and min–max spread)",
        "",
        (
            "| Level | Config | Model | Valid 1st Try | Correct Action "
            "| Intent F1 | Invented Rate | p50 ms | p95 ms |"
        ),
        "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for lvl in report["levels"]:
        m = lvl["metrics"]
        lines.append(
            f"| **{lvl['level']}** | {lvl['description']} | `{lvl['model']}` "
            f"| {_fmt_pct(m['valid_first_try'])} "
            f"| {_fmt_pct(m['correct_action'])} "
            f"| {_fmt_pct(m['intent_f1'])} "
            f"| {_fmt_pct(m['invented_detail_rate'])} "
            f"| {_fmt_ms(m['p50_latency_ms'])} "
            f"| {_fmt_ms(m['p95_latency_ms'])} |"
        )
    if report.get("skipped_levels"):
        lines.append("")
        for skipped in report["skipped_levels"]:
            lines.append(f"- Skipped `{skipped['level']}`: {skipped['reason']}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run HomeOps tool-calling quality ladder.")
    parser.add_argument("--runs", type=int, default=3, help="Number of runs per level (default 3)")
    parser.add_argument(
        "--levels",
        type=str,
        default="",
        help="Comma-separated subset of levels (e.g. L0,L1,L4). Defaults to all levels.",
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help="Merge newly run levels into existing evals/results/ladder.json.",
    )
    args = parser.parse_args()

    cfg = load_llm_config()
    probes = _load_probes()
    world = _seeded_world(date(2026, 12, 14))

    selected_names = (
        {x.strip().upper() for x in args.levels.split(",") if x.strip()}
        if args.levels
        else {lvl.level for lvl in LADDER_LEVELS}
    )

    level_results: list[dict[str, Any]] = []
    skipped_levels: list[dict[str, str]] = []

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = RESULTS_DIR / "ladder.json"
    md_path = RESULTS_DIR / "ladder.md"

    existing_by_level: dict[str, dict[str, Any]] = {}
    if args.merge and json_path.exists():
        existing = json.loads(json_path.read_text(encoding="utf-8"))
        existing_by_level = {item["level"]: item for item in existing.get("levels", [])}

    def _write_checkpoint() -> dict[str, Any]:
        by_level = dict(existing_by_level)
        for item in level_results:
            by_level[item["level"]] = item
        order = [lv.level for lv in LADDER_LEVELS]
        ordered_levels = [by_level[k] for k in order if k in by_level]
        active_skipped = [s for s in skipped_levels if s["level"] not in by_level]
        ckpt = {
            "probe_count": len(probes),
            "runs_per_level": args.runs,
            "levels": ordered_levels,
            "skipped_levels": active_skipped,
        }
        json_path.write_text(json.dumps(ckpt, indent=2) + "\n", encoding="utf-8")
        md_path.write_text(_render_markdown(ckpt), encoding="utf-8")
        return ckpt

    for lvl in LADDER_LEVELS:
        if lvl.level not in selected_names:
            continue
        model_tag = cfg.model_q8 if lvl.use_q8 else cfg.model
        if not model_tag or not _ollama_has_model(cfg.base_url, model_tag):
            reason = f"model `{model_tag}` not present in local Ollama"
            print(f"[SKIP] {lvl.level}: {reason}", flush=True)
            skipped_levels.append({"level": lvl.level, "reason": reason})
            _write_checkpoint()
            continue

        print(f"=== Running {lvl.level} ({lvl.description}) on {model_tag} ===", flush=True)
        client = OllamaClient(config=cfg, model_override=model_tag)
        # Warm up model once so load latency doesn't distort probe 1.
        with contextlib.suppress(Exception):
            understand_request(
                "Laundry Tuesday morning", world, date(2026, 12, 14), client, think=lvl.think
            )

        runs_data: list[dict[str, Any]] = []
        for r in range(1, args.runs + 1):
            run_metrics = _evaluate_run(lvl, probes, world, client)
            runs_data.append(run_metrics)
            print(
                f"  run {r}/{args.runs}: valid1={run_metrics['valid_first_try']:.2%}, "
                f"action={run_metrics['correct_action']:.2%}, "
                f"f1={run_metrics['intent_f1']:.2%}, "
                f"inv={run_metrics['invented_detail_rate']:.2%}, "
                f"p50={run_metrics['p50_latency_ms']:.0f}ms, "
                f"p95={run_metrics['p95_latency_ms']:.0f}ms",
                flush=True,
            )
        client.close()

        summary = {
            "valid_first_try": _mean_spread([d["valid_first_try"] for d in runs_data]),
            "correct_action": _mean_spread([d["correct_action"] for d in runs_data]),
            "intent_f1": _mean_spread([d["intent_f1"] for d in runs_data]),
            "invented_detail_rate": _mean_spread([d["invented_detail_rate"] for d in runs_data]),
            "p50_latency_ms": _mean_spread([d["p50_latency_ms"] for d in runs_data]),
            "p95_latency_ms": _mean_spread([d["p95_latency_ms"] for d in runs_data]),
        }
        level_results.append(
            {
                "level": lvl.level,
                "description": lvl.description,
                "model": model_tag,
                "config": lvl.model_dump(),
                "metrics": summary,
                "runs": runs_data,
            }
        )
        _write_checkpoint()

    report = _write_checkpoint()
    md_text = _render_markdown(report)
    print("\n" + md_text)
    print(f"Wrote {json_path} and {md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
