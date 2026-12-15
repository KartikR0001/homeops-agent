"""Rules-only (no-LLM) baseline dispatcher package."""

from homeops.baseline.assigner import AssignmentResult, assign_tasks
from homeops.baseline.parser import ParseResult, parse_request
from homeops.baseline.pipeline import run_baseline

__all__ = [
    "AssignmentResult",
    "ParseResult",
    "assign_tasks",
    "parse_request",
    "run_baseline",
]
