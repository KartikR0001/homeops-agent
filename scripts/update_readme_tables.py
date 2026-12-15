"""Regenerate README.md eval and ladder blocks strictly from files in evals/results/.

Never types numbers by hand: replaces only the text between:
- <!-- RESULTS:START --> ... <!-- RESULTS:END -->
- <!-- LADDER:START --> ... <!-- LADDER:END -->
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from scripts.latest_run import latest_run_dir

REPO_ROOT = Path(__file__).resolve().parent.parent
README_PATH = REPO_ROOT / "README.md"
RESULTS_ROOT = REPO_ROOT / "evals" / "results"


def _latest_results_md(suite: str = "golden", results_root: Path = RESULTS_ROOT) -> Path:
    return latest_run_dir(results_root, suite=suite, must_have="results.md") / "results.md"


def replace_block(readme_text: str, start_marker: str, end_marker: str, body: str) -> str:
    pattern = re.compile(
        rf"({re.escape(start_marker)}\n).*?(\n{re.escape(end_marker)})",
        flags=re.DOTALL,
    )
    if not pattern.search(readme_text):
        raise ValueError(f"Markers {start_marker} .. {end_marker} not found in README.md")
    return pattern.sub(rf"\g<1>{body.strip()}\g<2>", readme_text, count=1)


def main() -> int:
    parser = argparse.ArgumentParser(description="Inject generated eval/ladder tables into README.")
    parser.add_argument("--target", choices=["results", "ladder"], required=True)
    parser.add_argument(
        "--run-id", type=str, default=None, help="Specific run_id for --target results"
    )
    parser.add_argument("--suite", choices=["golden", "synthetic"], default="golden")
    args = parser.parse_args()

    readme = README_PATH.read_text(encoding="utf-8")
    if args.target == "ladder":
        src = RESULTS_ROOT / "ladder.md"
        if not src.exists():
            raise FileNotFoundError(f"{src} not found.")
        updated = replace_block(
            readme,
            "<!-- LADDER:START -->",
            "<!-- LADDER:END -->",
            src.read_text(encoding="utf-8"),
        )
        print(f"Updated README.md ladder block from {src}")
    else:
        src = (
            (RESULTS_ROOT / args.run_id / "results.md")
            if args.run_id
            else _latest_results_md(args.suite)
        )
        updated = replace_block(
            readme,
            "<!-- RESULTS:START -->",
            "<!-- RESULTS:END -->",
            src.read_text(encoding="utf-8"),
        )
        print(f"Updated README.md results block from {src}")

    README_PATH.write_text(updated, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
