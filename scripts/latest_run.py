"""Pick the most recently completed eval run.

Uses `completed_at` from each run's config.json. File modification times are not used
because git does not keep them, so in a fresh clone they say nothing about run order.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


def latest_run_dir(results_root: Path, *, suite: str | None = None, must_have: str = "") -> Path:
    """Return the finished run with the latest `completed_at`, optionally for one suite."""
    best: tuple[datetime, Path] | None = None
    for run_dir in results_root.iterdir():
        config_path = run_dir / "config.json"
        if not config_path.exists() or (must_have and not (run_dir / must_have).exists()):
            continue
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if suite is not None and config.get("suite") != suite:
            continue
        if not config.get("completed_at"):
            continue  # unfinished run
        completed = datetime.fromisoformat(config["completed_at"])
        if best is None or completed > best[0]:
            best = (completed, run_dir)
    if best is None:
        label = f"{suite} " if suite else ""
        raise FileNotFoundError(f"No finished {label}eval run found under {results_root}")
    return best[1]
