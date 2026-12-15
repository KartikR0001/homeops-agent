"""Offline unit tests for eval schemas, 30 golden scenarios, synthetic generator, and harness."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path

from evals.generate import generate_synthetic_scenarios
from evals.harness import load_scenarios, run_eval_suite
from evals.schema import ScenarioRunRecord
from homeops.llm.client import FakeLLMClient
from scripts.checker_agreement import compute_checker_agreement
from scripts.latest_run import latest_run_dir
from scripts.sample_for_review import sample_for_review
from scripts.update_readme_tables import replace_block

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_30_golden_scenarios_valid_category_counts_and_no_probe_duplicates() -> None:
    golden = load_scenarios("golden")
    assert len(golden) == 30
    counts = Counter(sc.category for sc in golden)
    assert counts == {
        "normal_english": 7,
        "hinglish": 4,
        "conflicting": 4,
        "impossible": 4,
        "ambiguous": 3,
        "disruption": 5,
        "approval_required": 2,
        "injection": 1,
    }

    probes = {
        json.loads(line)["text"].strip().lower()
        for line in (REPO_ROOT / "evals/probes/understand.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    }
    prompt_inputs: set[str] = set()
    for pf in (REPO_ROOT / "prompts/understand_v1.md", REPO_ROOT / "prompts/disruption_v1.md"):
        for m in re.finditer(r'^Input:\s*"([^"]+)"', pf.read_text(encoding="utf-8"), re.MULTILINE):
            prompt_inputs.add(m.group(1).strip().lower())

    golden_texts = {st.text.strip().lower() for sc in golden for st in sc.steps}
    assert not (golden_texts & probes)
    assert not (golden_texts & prompt_inputs)


def test_synthetic_generator_deterministic_and_valid() -> None:
    s1 = generate_synthetic_scenarios(count=40, seed=99)
    s2 = generate_synthetic_scenarios(count=40, seed=99)
    assert len(s1) == 40
    assert [x.model_dump(mode="json") for x in s1] == [x.model_dump(mode="json") for x in s2]
    assert all(x.id.startswith("S") for x in s1)


def test_harness_runs_offline_supports_resume_and_checker_audit(tmp_path: Path) -> None:
    results_dir = tmp_path / "results"
    traces_dir = tmp_path / "traces"

    # Run rules_only on first 10 golden scenarios (deterministic k=1).
    run_dir = run_eval_suite(
        suite="golden",
        variants=["rules_only"],
        k=3,
        seed=42,
        run_id="test_offline_run",
        limit=10,
        results_root=results_dir,
        traces_root=traces_dir,
    )
    assert (run_dir / "config.json").exists()
    assert (run_dir / "raw.jsonl").exists()
    assert (run_dir / "summary.json").exists()
    assert (run_dir / "results.md").exists()
    assert (run_dir / "failures.md").exists()

    lines_first = [
        line for line in (run_dir / "raw.jsonl").read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(lines_first) == 10

    # Resume same run_id -> must skip all 10 completed scenarios and append 0 duplicates!
    run_eval_suite(
        suite="golden",
        variants=["rules_only"],
        k=3,
        seed=42,
        resume_run_id="test_offline_run",
        limit=10,
        results_root=results_dir,
        traces_root=traces_dir,
    )
    lines_resumed = [
        line for line in (run_dir / "raw.jsonl").read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(lines_resumed) == 10

    # Checker audit flow: sample_for_review -> label -> checker_agreement -> results.md updated.
    sample_path = sample_for_review(run_dir, n=6, seed=7)
    sample_doc = json.loads(sample_path.read_text(encoding="utf-8"))
    assert len(sample_doc["items"]) == 6
    for idx, item in enumerate(sample_doc["items"]):
        # Agree on 5/6 items, disagree on 1 to verify non-trivial kappa & agreement calculation.
        item["human_pass"] = item["auto_pass"] if idx < 5 else (not item["auto_pass"])
    sample_path.write_text(json.dumps(sample_doc, indent=2) + "\n", encoding="utf-8")

    agreement = compute_checker_agreement(run_dir)
    assert agreement["labeled_count"] == 6
    assert agreement["agreements"] == 5
    results_md = (run_dir / "results.md").read_text(encoding="utf-8")
    assert "83.3%" in results_md


def test_latest_run_uses_completed_at_not_file_times(tmp_path: Path) -> None:
    runs = {
        "newer": ("golden", "2026-12-15T21:58:41+05:30"),
        "older": ("golden", "2026-12-15T04:37:31+05:30"),
        "unfinished": ("golden", None),
        "other_suite": ("synthetic", "2026-12-16T04:00:00+05:30"),
    }
    for age, (name, (suite, completed_at)) in enumerate(runs.items()):
        cfg = tmp_path / name / "config.json"
        cfg.parent.mkdir()
        cfg.write_text(json.dumps({"suite": suite, "completed_at": completed_at}))
        os.utime(cfg, (1_000 + age, 1_000 + age))  # "newer" has the oldest file time

    assert latest_run_dir(tmp_path, suite="golden").name == "newer"


def test_harness_llm_variant_offline_with_fake_client(tmp_path: Path) -> None:
    fake = FakeLLMClient(
        [
            {
                "action": "submit_intents",
                "intents": [
                    {
                        "type": "cleaning",
                        "details": "kitchen",
                        "days": ["wednesday"],
                        "time_word": "morning",
                    }
                ],
            },
            {"assignments": [{"task": "T1", "helper": "H1", "slot": "S1"}]},
            {"text": "Confirmed: Priya S will clean your kitchen Wed 08:00-09:00."},
        ]
    )
    run_dir = run_eval_suite(
        suite="golden",
        variants=["llm_validator"],
        k=1,
        run_id="test_fake_llm",
        limit=1,  # G01
        client_override=fake,
        results_root=tmp_path / "results",
        traces_root=tmp_path / "traces",
    )
    rec = ScenarioRunRecord.model_validate_json(
        (run_dir / "raw.jsonl").read_text(encoding="utf-8").strip()
    )
    assert rec.scenario_id == "G01"
    assert rec.passed is True
    assert rec.outcome_correct is True
    assert rec.extraction_f1 == 1.0
    assert rec.schedule_valid is True


def test_readme_block_replacement() -> None:
    readme = "Header\n<!-- RESULTS:START -->\nold\n<!-- RESULTS:END -->\nFooter\n"
    updated = replace_block(readme, "<!-- RESULTS:START -->", "<!-- RESULTS:END -->", "| new |")
    assert "old" not in updated
    assert "| new |" in updated
    assert updated.startswith("Header\n") and updated.endswith("\nFooter\n")
