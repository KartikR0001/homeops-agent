"""Compare manual human labels against the automatic eval checker and update results.md."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from evals.harness import (
    RESULTS_ROOT,
    render_results_markdown,
    summarize_records,
)
from evals.schema import EvalRunConfig, ScenarioRunRecord


def _cohens_kappa(tp: int, tn: int, fp: int, fn: int) -> float:
    total = tp + tn + fp + fn
    if total == 0:
        return 0.0
    p_o = (tp + tn) / total
    p_yes = ((tp + fp) / total) * ((tp + fn) / total)
    p_no = ((tn + fn) / total) * ((tn + fp) / total)
    p_e = p_yes + p_no
    if abs(1.0 - p_e) < 1e-12:
        return 1.0 if abs(p_o - 1.0) < 1e-12 else 0.0
    return round((p_o - p_e) / (1.0 - p_e), 4)


def compute_checker_agreement(run_dir: Path) -> dict[str, Any]:
    """Compute agreement between human_pass and auto_pass in review_sample.json and refresh docs."""
    sample_path = run_dir / "review_sample.json"
    if not sample_path.exists():
        raise FileNotFoundError(
            f"{sample_path} not found. "
            f"Run scripts/sample_for_review.py --run-id {run_dir.name} first."
        )

    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    items = sample.get("items", [])
    labeled = [it for it in items if isinstance(it.get("human_pass"), bool)]
    if not labeled:
        raise ValueError(
            f"No labeled items in {sample_path}. Set 'human_pass' to true/false on sampled items."
        )

    tp = sum(1 for it in labeled if it["auto_pass"] and it["human_pass"])
    tn = sum(1 for it in labeled if (not it["auto_pass"]) and (not it["human_pass"]))
    fp = sum(1 for it in labeled if it["auto_pass"] and (not it["human_pass"]))
    fn = sum(1 for it in labeled if (not it["auto_pass"]) and it["human_pass"])
    agreements = tp + tn
    n = len(labeled)

    report: dict[str, Any] = {
        "run_id": run_dir.name,
        "sample_size": len(items),
        "labeled_count": n,
        "agreements": agreements,
        "agreement_rate": round(agreements / n, 4),
        "cohens_kappa": _cohens_kappa(tp, tn, fp, fn),
        "confusion": {"tp": tp, "tn": tn, "fp": fp, "fn": fn},
        "disagreements": [
            {
                "scenario_id": it["scenario_id"],
                "variant": it["variant"],
                "auto_pass": it["auto_pass"],
                "human_pass": it["human_pass"],
                "human_notes": it.get("human_notes", ""),
            }
            for it in labeled
            if it["auto_pass"] != it["human_pass"]
        ],
    }

    out_path = run_dir / "checker_agreement.json"
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    # Re-render summary.json and results.md with the measured agreement number.
    config_path = run_dir / "config.json"
    raw_path = run_dir / "raw.jsonl"
    if config_path.exists() and raw_path.exists():
        run_config = EvalRunConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
        records = [
            ScenarioRunRecord.model_validate_json(line)
            for line in raw_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        summary = summarize_records(records, run_config.variants, checker_agreement=report)
        (run_dir / "summary.json").write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8"
        )
        (run_dir / "results.md").write_text(
            render_results_markdown(run_config, summary), encoding="utf-8"
        )

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Compute human vs automatic checker agreement.")
    parser.add_argument("--run-id", type=str, required=True, help="Run ID under evals/results/.")
    args = parser.parse_args()

    run_dir = RESULTS_ROOT / args.run_id
    report = compute_checker_agreement(run_dir)
    print(
        f"Checker agreement for {args.run_id}: "
        f"{report['agreement_rate'] * 100:.1f}% "
        f"({report['agreements']}/{report['labeled_count']}), "
        f"Cohen's kappa={report['cohens_kappa']:.2f}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
