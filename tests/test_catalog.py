"""Unit tests for the YAML task catalog."""

from homeops.catalog import load_catalog
from homeops.models import Skill, TaskType


def test_catalog_resolves_standard_tasks() -> None:
    catalog = load_catalog()

    kitchen = catalog.resolve(TaskType.DEEP_CLEANING, details="kitchen")
    assert kitchen.duration_min == 180
    assert kitchen.required_skills == {Skill.DEEP_CLEANING}

    laundry = catalog.resolve(TaskType.LAUNDRY)
    assert laundry.duration_min == 60
    assert laundry.required_skills == {Skill.LAUNDRY}

    dinner_2 = catalog.resolve(TaskType.COOKING, details="dinner", people_count=2)
    assert dinner_2.duration_min == 60
    assert dinner_2.required_skills == {Skill.COOKING}

    dinner_4 = catalog.resolve(TaskType.COOKING, details="dinner", people_count=4)
    assert dinner_4.duration_min == 80
    assert dinner_4.required_skills == {Skill.COOKING}
