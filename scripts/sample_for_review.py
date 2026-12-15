"""Sample 10 random eval outputs for manual human labeling (checker audit).

Reads evals/results/<run_id>/raw.jsonl and writes review_sample.json containing
scenario details, expected vs actual summaries, trace paths, and blank human_pass
fields for unbiased manual grading before running scripts/checker_agreement.py.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any

from evals.harness import GOLDEN_DIR, RESULTS_ROOT, SYNTHETIC_DIR
from evals.schema import EvalScenario, ScenarioRunRecord
from scripts.latest_run import latest_run_dir


def _latest_run_dir(results_root: Path = RESULTS_ROOT) -> Path:
    return latest_run_dir(results_root, must_have="raw.jsonl")


def sample_for_review(
    run_dir: Path,
    *,
    n: int = 10,
    seed: int = 42,
    variant: str | None = None,
) -> Path:
    """Pick n random records from raw.jsonl (stratified across pass/fail when available)."""
    raw_path = run_dir / "raw.jsonl"
    records = [
        ScenarioRunRecord.model_validate_json(line)
        for line in raw_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if variant:
        records = [r for r in records if r.variant == variant]
    if not records:
        raise ValueError(f"No records found in {raw_path} (variant={variant!r})")

    rng = random.Random(seed)
    passed = [r for r in records if r.passed]
    failed = [r for r in records if not r.passed]

    chosen: list[ScenarioRunRecord] = []
    target = min(n, len(records))
    if passed and failed and target >= 2:
        n_fail = min(len(failed), max(1, target // 2))
        n_pass = min(len(passed), target - n_fail)
        chosen.extend(rng.sample(failed, k=n_fail))
        chosen.extend(rng.sample(passed, k=n_pass))
        rem_pool = [r for r in records if r not in chosen]
        if len(chosen) < target and rem_pool:
            chosen.extend(rng.sample(rem_pool, k=min(target - len(chosen), len(rem_pool))))
        rng.shuffle(chosen)
    else:
        chosen = rng.sample(records, k=target)

    # Load scenario text for readable manual review.
    scenario_texts: dict[str, list[str]] = {}
    for sdir in (GOLDEN_DIR, SYNTHETIC_DIR):
        if sdir.exists():
            for p in sdir.glob("*.json"):
                sc = EvalScenario.model_validate_json(p.read_text(encoding="utf-8"))
                scenario_texts[sc.id] = [f"[{st.type}] {st.text}" for st in sc.steps]

    items: list[dict[str, Any]] = []
    for idx, rec in enumerate(chosen, start=1):
        items.append(
            {
                "sample_index": idx,
                "scenario_id": rec.scenario_id,
                "category": rec.category,
                "variant": rec.variant,
                "run_idx": rec.run_idx,
                "steps": scenario_texts.get(rec.scenario_id, []),
                "expected_outcomes": rec.expected_outcomes,
                "actual_outcomes": rec.actual_outcomes,
                "actual_summary": rec.actual_summary,
                "trace_paths": rec.trace_paths,
                "auto_pass": rec.passed,
                "auto_failures": rec.failures,
                "human_pass": None,
                "human_notes": "",
            }
        )

    out_path = run_dir / "review_sample.json"
    out_path.write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "seed": seed,
                "sample_size": len(items),
                "instructions": (
                    "Inspect each item (and its trace_paths) and set human_pass to true or false, "
                    "then run scripts/checker_agreement.py --run-id "
                    f"{run_dir.name}."
                ),
                "items": items,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Sample eval outputs for manual checker audit.")
    parser.add_argument("--run-id", type=str, default=None, help="Run ID under evals/results/.")
    parser.add_argument("--n", type=int, default=10, help="Number of outputs to sample.")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--variant", type=str, default=None, help="Optional variant filter.")
    args = parser.parse_args()

    run_dir = (RESULTS_ROOT / args.run_id) if args.run_id else _latest_run_dir()
    out_path = sample_for_review(run_dir, n=args.n, seed=args.seed, variant=args.variant)
    print(f"Wrote {args.n}-item review sample to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
