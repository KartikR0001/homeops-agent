"""Task catalog loader for default durations and required skills."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from homeops.models import Skill, TaskType

DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent.parent / "data" / "task_catalog.yaml"


class TaskSpec(BaseModel):
    """Resolved duration and required skills for a task."""

    duration_min: int = Field(gt=0)
    required_skills: set[Skill]


class _DetailEntry(BaseModel):
    duration_min: int | None = Field(default=None, gt=0)
    required_skills: list[Skill] | None = None
    base_people: int | None = Field(default=None, gt=0)
    extra_min_per_person: int | None = Field(default=None, ge=0)


class _TaskCatalogEntry(BaseModel):
    default_duration_min: int = Field(gt=0)
    required_skills: list[Skill]
    base_people: int | None = Field(default=None, gt=0)
    extra_min_per_person: int = Field(default=0, ge=0)
    details: dict[str, _DetailEntry] = Field(default_factory=dict)


class _RawCatalog(BaseModel):
    tasks: dict[TaskType, _TaskCatalogEntry]


class TaskCatalog:
    """Loads and resolves task durations and required skills from YAML."""

    def __init__(self, entries: dict[TaskType, _TaskCatalogEntry]) -> None:
        self._entries = entries

    @classmethod
    def from_yaml(cls, path: Path = DEFAULT_CATALOG_PATH) -> TaskCatalog:
        raw_data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
        parsed = _RawCatalog.model_validate(raw_data)
        return cls(parsed.tasks)

    def resolve(
        self,
        task_type: TaskType,
        details: str = "",
        people_count: int | None = None,
    ) -> TaskSpec:
        """Resolve duration and required skills for a task type, details, and people count."""
        entry = self._entries[task_type]
        duration = entry.default_duration_min
        skills = set(entry.required_skills)
        base_people = entry.base_people
        extra_per_person = entry.extra_min_per_person

        normalized_details = details.strip().lower().replace(" ", "_")
        if normalized_details:
            matched_detail: _DetailEntry | None = entry.details.get(normalized_details)
            if matched_detail is None:
                for key, detail_entry in entry.details.items():
                    if key in normalized_details:
                        matched_detail = detail_entry
                        break
            if matched_detail is not None:
                if matched_detail.duration_min is not None:
                    duration = matched_detail.duration_min
                if matched_detail.required_skills is not None:
                    skills = set(matched_detail.required_skills)
                if matched_detail.base_people is not None:
                    base_people = matched_detail.base_people
                if matched_detail.extra_min_per_person is not None:
                    extra_per_person = matched_detail.extra_min_per_person

        if people_count is not None and base_people is not None and people_count > base_people:
            duration += (people_count - base_people) * extra_per_person

        return TaskSpec(duration_min=duration, required_skills=skills)


def load_catalog(path: Path = DEFAULT_CATALOG_PATH) -> TaskCatalog:
    """Load the task catalog from YAML."""
    return TaskCatalog.from_yaml(path)
