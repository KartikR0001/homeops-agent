"""Trace every number in README.md and docs/*.md to a results file.

Sources (all under evals/results/, plus a few clearly labelled config values):
- <run>/summary.json   metric means and std (also as percentages)
- ladder.json          ladder means and min/max
- <run>/config.json     k, seed, timestamps
- <run>/raw.jsonl      scenario counts and summed latency (derived, labelled)
- DERIVED              a few named ratios computed here from the files above
- CONFIG               an explicit, labelled allow-list (ports, versions, limits)

A number matches only if it equals the source value rounded to the number of
decimals it is written with. Anything else is UNTRACED and the script exits 1.

Usage: python scripts/trace_numbers.py [--run-id golden_k5] [--quiet] [files...]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so `python scripts/trace_numbers.py` also works

from scripts.latest_run import latest_run_dir  # noqa: E402

RESULTS = ROOT / "evals" / "results"

# Explicit, labelled values that are not eval results. Keep this short.
CONFIG: dict[float, str] = {
    8: "model size in the Qwen3 8B name (config/llm.yaml)",
    8000: "config: API port",
    5173: "config: web dev port",
    11434: "config: Ollama port",
    8192: "config: num_ctx (config/llm.yaml)",
    15: "config: keep_alive 15m (config/llm.yaml)",
    7881: "G08 native assign prompt_tokens, traces/golden_k5 (local, git-ignored)",
    3.11: "config: min Python version",
    3.12: "config: uv Python version",
    200: "config: synthetic count (Makefile)",
    120: "config: timeout_seconds (config/llm.yaml)",
    2: "approval rule: start shift over 2 hours (DOMAIN_RULES.md)",
}


def latest_golden_dir(run_id: str | None) -> Path:
    return RESULTS / run_id if run_id else latest_run_dir(RESULTS, suite="golden")


PERCENT_KEYS = (
    "accuracy",
    "precision",
    "recall",
    "f1",
    "rate",
    "continuity",
    "valid_first_try",
    "correct_action",
    "validity",
    "pass_rate",
    "agreement",
)


class Corpus:
    """Each entry is (value, label, kind). kind is metric, percent, count or config."""

    def __init__(self) -> None:
        self.items: list[tuple[float, str, str]] = []

    def add(self, value: float, label: str, kind: str = "metric") -> None:
        self.items.append((float(value), label, kind))

    def find(self, text: str, suffix: str) -> str | None:
        clean = text.replace(",", "")
        dec = len(clean.split(".")[1]) if "." in clean else 0
        target = float(clean)
        big_int = dec == 0 and target >= 100
        for value, label, kind in self.items:
            if suffix == "%":
                if kind != "percent":
                    continue
                cands = [value * 100]
            elif suffix == "s":
                if kind != "metric" or not ("ms" in label or "latency" in label):
                    continue
                cands = [value / 1000]
            elif dec == 0 and target < 100 and suffix == "":
                if kind not in ("count", "config"):
                    continue
                cands = [value]
            elif suffix in ("x", "×"):
                cands = [value] if kind == "metric" else []
            else:
                if kind == "percent":
                    cands = [value]  # a bare 0.69 style fraction, or a bare std
                elif kind in ("metric", "count", "config"):
                    cands = [value]
                else:
                    cands = []
                if not (dec > 0 or big_int or kind in ("count", "config")):
                    cands = []
            for c in cands:
                if round(c, dec) == round(target, dec):
                    return label
        return None


def _is_percent_key(path: str) -> bool:
    last = path.split(".metrics.")[-1].split(".")[0] if ".metrics." in path else path
    return any(k in last for k in PERCENT_KEYS) and "rate_ms" not in last


def walk(obj: object, prefix: str, corpus: Corpus, in_metrics: bool = False) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("runs", "probes", "scenarios_per_run"):
                continue  # raw per-run and per-probe values are not headline numbers
            walk(v, f"{prefix}.{k}" if prefix else str(k), corpus, in_metrics or k == "metrics")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            walk(v, f"{prefix}[{i}]", corpus, in_metrics)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool) and in_metrics:
        kind = "percent" if _is_percent_key(prefix) else "metric"
        corpus.add(obj, prefix, kind)


def build_corpus(run_dir: Path) -> Corpus:
    c = Corpus()
    summary = run_dir / "summary.json"
    s = json.loads(summary.read_text())
    walk(s, f"{run_dir.name}/summary.json", c)
    audit = s.get("checker_agreement")
    if isinstance(audit, dict):
        for key in ("agreements", "labeled_count", "sample_size"):
            c.add(audit[key], f"{run_dir.name}/summary.json:checker_agreement.{key}", "count")
        c.add(
            audit["agreement_rate"],
            f"{run_dir.name}/summary.json:checker_agreement.agreement_rate",
            "percent",
        )
        c.add(audit["cohens_kappa"], f"{run_dir.name}/summary.json:checker_agreement.cohens_kappa")
    walk(json.loads((RESULTS / "ladder.json").read_text()), "ladder.json", c)
    cfg = json.loads((run_dir / "config.json").read_text())
    for k in ("k", "seed", "num_ctx", "ram_gb"):
        if k in cfg:
            c.add(cfg[k], f"{run_dir.name}/config.json:{k}", "config")

    def metric(variant: str, key: str) -> float:
        for v in s["variants"]:
            if v["variant"] == variant:
                return float(v["metrics"][key]["mean"])
        raise KeyError(variant)

    lad = {
        lv["level"]: lv["metrics"]
        for lv in json.loads((RESULTS / "ladder.json").read_text())["levels"]
    }

    def reduction(a: float, b: float) -> float:
        return round((a - b) / a * 100, 1)

    # Named derived values. Each is labelled with its formula.
    v95, s95 = metric("llm_validator", "p95_latency_ms"), metric("llm_solver", "p95_latency_ms")
    vt, st = (
        metric("llm_validator", "tokens_per_scenario"),
        metric("llm_solver", "tokens_per_scenario"),
    )
    th95 = metric("llm_validator_think", "p95_latency_ms")
    nt = metric("llm_validator_native", "tokens_per_scenario")
    derived = {
        "derived: p95 drop solver vs validator %": reduction(v95, s95),
        "derived: tokens drop solver vs validator %": reduction(vt, st),
        "derived: p95 think / validator x": th95 / v95,
        "derived: tokens native / prefetch x": nt / vt,
        "derived: L5/L4 p50 x": lad["L5"]["p50_latency_ms"]["mean"]
        / lad["L4"]["p50_latency_ms"]["mean"],
        "derived: L5/L4 p95 x": lad["L5"]["p95_latency_ms"]["mean"]
        / lad["L4"]["p95_latency_ms"]["mean"],
    }
    for label, val in derived.items():
        if label.endswith("%"):
            c.add(val / 100, label, "percent")  # written as e.g. 49.4%
        else:
            c.add(val, label)

    raw = run_dir / "raw.jsonl"
    if raw.exists():
        rows = [json.loads(line) for line in raw.read_text().splitlines() if line.strip()]
        per_variant_ms: dict[str, float] = defaultdict(float)
        for r in rows:
            per_variant_ms[r["variant"]] += float(r["latency_ms"])
        for var, ms in per_variant_ms.items():
            c.add(ms / 60000, f"derived: summed scenario latency minutes ({var})")
        c.add(
            sum(per_variant_ms.values()) / 60000, "derived: summed scenario latency minutes (all)"
        )
        ref = [r for r in rows if r["variant"] == "llm_validator" and r["run_idx"] == 1]
        c.add(len(ref), "derived: scenarios per run (raw.jsonl)", "count")
        c.add(sum(1 for r in ref if r["clarify_expected"]), "derived: n clarify scenarios", "count")
        c.add(
            sum(1 for r in ref if r["disruption_applicable"]),
            "derived: n disruption scenarios",
            "count",
        )
        c.add(sum(1 for r in ref if r["refusal_expected"]), "derived: n refusal scenarios", "count")
        c.add(len(rows), "derived: total records", "count")
        c.add(
            sum(1 for r in ref if r["approval_expected_codes"]),
            "derived: n approval scenarios",
            "count",
        )
        think = [r for r in rows if r["variant"] == "llm_validator_think"]
        c.add(len(think), "derived: thinking-variant records", "count")
        c.add(
            sum(1 for r in think if any("ReadTimeout" in str(x) for x in r["failures"])),
            "derived: thinking-variant records with ReadTimeout",
            "count",
        )
        # Outcome accuracy on the cells where the thinking variant did not time out.
        timed_out = {
            (r["scenario_id"], r["run_idx"])
            for r in think
            if any("ReadTimeout" in str(x) for x in r["failures"])
        }
        c.add(sum(1 for r in think if not r["passed"]), "derived: thinking-variant fails", "count")
        for var in ("llm_validator_think", "llm_validator"):
            kept = [
                r
                for r in rows
                if r["variant"] == var and (r["scenario_id"], r["run_idx"]) not in timed_out
            ]
            right = sum(1 for r in kept if r["outcome_correct"])
            label = f"derived: {var} outcomes right, timed-out cells removed"
            c.add(right, label, "count")
            c.add(len(kept), f"derived: {var} records, timed-out cells removed", "count")
            if kept:
                c.add(right / len(kept), label, "percent")
        for r in rows:
            c.add(r["prompt_tokens"], "raw.jsonl: per-record prompt_tokens")
        c.add(sum(1 for r in rows if not r["passed"]), "derived: failed scenario runs", "count")
    if cfg.get("started_at") and cfg.get("completed_at"):
        from datetime import datetime

        mins = (
            datetime.fromisoformat(cfg["completed_at"]) - datetime.fromisoformat(cfg["started_at"])
        ).total_seconds() / 60
        c.add(mins, "derived: wall-clock minutes (config.json timestamps)")
        c.add(mins / 60, "derived: wall-clock hours (config.json timestamps)")
        c.add(int(mins // 60), "derived: wall-clock whole hours", "count")
        c.add(round(mins % 60), "derived: wall-clock remaining minutes", "count")
    ladder = json.loads((RESULTS / "ladder.json").read_text())
    c.add(ladder["probe_count"], "ladder.json:probe_count", "count")
    c.add(ladder["runs_per_level"], "ladder.json:runs_per_level", "count")

    # Counts from the repo itself.
    log = (ROOT / "BUILD_LOG.md").read_text()
    c.add(len(re.findall(r"^## ", log, flags=re.M)), "derived: BUILD_LOG entries", "count")
    try:
        out = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout
        per_file = re.findall(r"^\S+\.py: (\d+)$", out, flags=re.M)
        if per_file:
            c.add(sum(int(n) for n in per_file), "derived: pytest --collect-only", "count")
    except (subprocess.SubprocessError, OSError):
        pass
    scen = list((ROOT / "evals" / "scenarios" / "golden").glob("G*.json"))
    c.add(len(scen), "derived: golden scenario files", "count")
    if scen:
        c.add(100 / len(scen), "derived: one scenario as points of 30")
    for val, label in CONFIG.items():
        c.add(val, label, "config")
    for val in (0, 1):
        c.add(val, "trivial integer 0/1", "config")
    return c


SKIP_PATTERNS = [
    r"```.*?```",  # fenced code blocks (commands, mermaid)
    r"<!--.*?-->",
    r"https?://\S+",
    r"\]\([^)]*\)",  # link targets
    r"\b\d{4}-\d{2}-\d{2}(?:T[\d:.+-]+)?",  # dates / timestamps
    r"\b\d{1,2}:\d{2}(?:[-–]\d{1,2}:\d{2})?",  # clock times and ranges
    r"\b[0-9a-f]{8}\b",  # short hashes
    r"[A-Za-z_]+[A-Za-z_]*\d+[A-Za-z_\d]*",  # ids such as G21, H3, B_SEED_1, qwen3, L0
    r"\b\d+\.\d+\.\d+\b",  # version strings
    r"\b\d+p\b",  # video resolution
    r"^\s*\d+\.\s",  # numbered list markers
    r"^#+\s.*$",  # headings
]


BLOCKS = {
    "RESULTS": lambda run_dir: run_dir / "results.md",
    "LADDER": lambda run_dir: RESULTS / "ladder.md",
}


def check_blocks(path: Path, run_dir: Path) -> list[tuple[str, int, str]]:
    """Generated README blocks must equal their source file exactly."""
    rows: list[tuple[str, int, str]] = []
    text = path.read_text()
    for name, src in BLOCKS.items():
        m = re.search(rf"<!-- {name}:START -->\n(.*?)\n<!-- {name}:END -->", text, flags=re.S)
        if not m:
            continue
        line = text[: m.start()].count("\n") + 1
        src_file = src(run_dir)
        same = m.group(1).strip() == src_file.read_text().strip()
        rows.append(
            (
                f"{name} block",
                line,
                f"{src_file.relative_to(ROOT)} (identical)" if same else "UNTRACED",
            )
        )
    return rows


def scan(path: Path, corpus: Corpus) -> list[tuple[str, int, str]]:
    rows: list[tuple[str, int, str]] = []
    text = path.read_text()

    def blank(m: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", m.group())

    # Generated blocks are checked byte-for-byte by check_blocks(); code and comments are skipped.
    text = re.sub(r"<!-- (RESULTS|LADDER):START -->.*?<!-- \1:END -->", blank, text, flags=re.S)
    text = re.sub(r"```.*?```", blank, text, flags=re.S)
    text = re.sub(r"<!--.*?-->", blank, text, flags=re.S)
    # Numbers inside quoted request text are quotes, not claims.
    text = re.sub(r'"[^"\n]{3,}"', blank, text)
    for i, line in enumerate(text.splitlines(), start=1):
        work = line
        for pat in SKIP_PATTERNS[2:]:
            work = re.sub(pat, lambda m: " " * len(m.group()), work, flags=re.M)
        for m in re.finditer(
            r"(?<![\w.])(\d+(?:,\d{3})*(?:\.\d+)?)(\s?%|\s?[x×]|\s?ms\b|\s?s\b)?", work
        ):
            tok = m.group(1)
            suffix = (m.group(2) or "").strip()
            if suffix == "ms":
                suffix = ""
            label = corpus.find(tok, suffix)
            rows.append((tok + (m.group(2) or "").strip(), i, label or "UNTRACED"))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--quiet", action="store_true", help="print only UNTRACED rows")
    ap.add_argument("files", nargs="*")
    args = ap.parse_args()

    run_dir = latest_golden_dir(args.run_id)
    corpus = build_corpus(run_dir)
    files = [Path(f) for f in args.files] or [
        ROOT / "README.md",
        *sorted((ROOT / "docs").glob("*.md")),
    ]

    untraced = 0
    total = 0
    print(f"run: {run_dir.relative_to(ROOT)}")
    print(f"{'number':<14} | {'file:line':<28} | source")
    print("-" * 90)
    for f in files:
        for num, line, label in [*check_blocks(f, run_dir), *scan(f, corpus)]:
            total += 1
            if label == "UNTRACED":
                untraced += 1
            if not args.quiet or label == "UNTRACED":
                where = f"{f.relative_to(ROOT)}:{line}"
                print(f"{num:<14} | {where:<28} | {label}")
    print("-" * 90)
    print(f"{total} numbers checked, {untraced} UNTRACED")
    return 1 if untraced else 0


if __name__ == "__main__":
    sys.exit(main())
