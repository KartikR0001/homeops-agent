"""Seeded synthetic scenario generator for HomeOps evaluation (~200 scenarios).

Generates deterministic scenarios with ground-truth outcomes, normalized tasks,
approval expectations, and affected booking references known by construction.
Synthetic scenarios are always stored separately from evals/scenarios/golden/.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from evals.schema import (
    ClarifyTopic,
    EvalScenario,
    ExpectedTask,
    ScenarioExpected,
    ScenarioStep,
)
from homeops.catalog import load_catalog
from homeops.db import create_db_engine, create_session_factory, init_db
from homeops.models import AgentOutcome, Skill, TaskType
from homeops.seed import seed_world
from homeops.time_rules import IST, TIME_WORD_BOUNDS, TimeWord

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SYNTHETIC_DIR = REPO_ROOT / "evals" / "scenarios" / "synthetic"
DEFAULT_WEEK_START = date(2026, 12, 14)

DayLiteral = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_DAYS_MON_SAT: tuple[tuple[DayLiteral, str, str], ...] = (
    ("monday", "Monday", "somvar"),
    ("tuesday", "Tuesday", "mangalvar"),
    ("wednesday", "Wednesday", "budhvar"),
    ("thursday", "Thursday", "guruvar"),
    ("friday", "Friday", "shukravar"),
    ("saturday", "Saturday", "shanivar"),
)

_TIME_WORDS: tuple[tuple[TimeWord, str, str], ...] = (
    (TimeWord.MORNING, "morning", "subah"),
    (TimeWord.AFTERNOON, "afternoon", "dopahar"),
    (TimeWord.EVENING, "evening", "shaam"),
)

_UNSUPPORTED_TEMPLATES: tuple[str, ...] = (
    "Fix my washing machine on {day} {tw}",
    "Need a carpenter to repair a cupboard door on {day} {tw}",
    "Send a gardener to trim balcony plants on {day} {tw}",
    "Book a pet groomer for my dog on {day} {tw}",
    "Need a painter for one bedroom wall on {day} {tw}",
    "Send a pest control technician on {day} {tw}",
)

_UNSERVED_AREAS: tuple[str, ...] = (
    "Indiranagar",
    "Whitefield",
    "Marathahalli",
    "Jayanagar",
    "Hebbal",
    "Yelahanka",
)

_AMBIGUOUS_TEMPLATES: tuple[tuple[str, ClarifyTopic], ...] = (
    ("Need someone to clean the kitchen sometime", "day_or_time"),
    ("Please send a helper for laundry whenever free", "day_or_time"),
    ("Could someone iron clothes this week?", "day_or_time"),
    ("Need help with dishwashing in the evening", "day"),
    ("Cook lunch for 3 people in the afternoon", "day"),
    ("ghar ki safai kabhi bhi karwa dena", "day_or_time"),
    ("kapde istri karwane hain is hafte", "day_or_time"),
)


def _window_str(tw: TimeWord) -> str:
    st, et = TIME_WORD_BOUNDS[tw]
    return f"{st.strftime('%H:%M')}-{et.strftime('%H:%M')}"


def _household_continuity_skills(
    week_start: date,
) -> tuple[
    list[str],
    dict[str, set[Skill]],
    list[tuple[str, str, str, int, int]],
]:
    """Inspect seed:42 households, their continuity skills, and seeded bookings."""
    eng = create_db_engine("sqlite:///:memory:")
    init_db(eng)
    with create_session_factory(eng)() as s:
        seeded = seed_world(s, week_start=week_start, seed=42)

    helper_map = {h.id: h for h in seeded.helpers}
    hh_ids = [hh.id for hh in seeded.households]
    cont_skills: dict[str, set[Skill]] = {hh_id: set() for hh_id in hh_ids}
    for item in seeded.history:
        if item.times_served > 0 and item.helper_id in helper_map:
            cont_skills.setdefault(item.household_id, set()).update(
                helper_map[item.helper_id].skills
            )

    # (booking_id, helper_id, helper_name, day_offset, hour)
    seeded_bks: list[tuple[str, str, str, int, int]] = []
    for b in seeded.bookings:
        s_ist = b.start.astimezone(IST)
        seeded_bks.append(
            (
                b.id,
                b.helper_id,
                helper_map[b.helper_id].name,
                (s_ist.date() - week_start).days,
                s_ist.hour,
            )
        )
    return hh_ids, cont_skills, seeded_bks


def generate_synthetic_scenarios(
    count: int = 200,
    seed: int = 12345,
    *,
    week_start: date = DEFAULT_WEEK_START,
    output_dir: Path | None = None,
) -> list[EvalScenario]:
    """Deterministically generate `count` synthetic EvalScenarios with known expectations."""
    rng = random.Random(seed)
    catalog = load_catalog()
    hh_ids, cont_skills, seeded_bks = _household_continuity_skills(week_start)

    # Feasible (task_type, detail, en_phrase, hi_phrase, allowed_time_words, people_opt)
    feasible_specs: list[tuple[TaskType, str, str, str, tuple[TimeWord, ...], bool]] = [
        (
            TaskType.CLEANING,
            "kitchen",
            "Clean the kitchen",
            "kitchen saaf karwana hai",
            (TimeWord.MORNING, TimeWord.AFTERNOON),
            False,
        ),
        (
            TaskType.CLEANING,
            "bathroom",
            "Clean the bathroom",
            "bathroom ki safai karwani hai",
            (TimeWord.MORNING, TimeWord.AFTERNOON),
            False,
        ),
        (
            TaskType.LAUNDRY,
            "",
            "Do laundry",
            "kapde dhona hai",
            (TimeWord.MORNING, TimeWord.AFTERNOON),
            False,
        ),
        (
            TaskType.IRONING,
            "",
            "Iron clothes",
            "kapde istri karne hain",
            (TimeWord.MORNING, TimeWord.AFTERNOON),
            False,
        ),
        (
            TaskType.COOKING,
            "dinner",
            "Cook dinner for {n} people",
            "{n} logon ka raat ka khana banana hai",
            (TimeWord.EVENING,),
            True,
        ),
        (
            TaskType.COOKING,
            "lunch",
            "Cook lunch for {n} people",
            "{n} logon ka dopahar ka khana banana hai",
            (TimeWord.AFTERNOON,),
            True,
        ),
        (
            TaskType.DISHWASHING,
            "",
            "Wash dishes",
            "bartan dhona hai",
            (TimeWord.MORNING, TimeWord.EVENING),
            False,
        ),
        (
            TaskType.DEEP_CLEANING,
            "kitchen",
            "Deep clean the kitchen",
            "kitchen ki deep safai karwani hai",
            (TimeWord.MORNING,),
            False,
        ),
    ]

    scenarios: list[EvalScenario] = []
    # Mix: 45% synthetic_english, 20% synthetic_hinglish, 15% synthetic_impossible,
    # 10% synthetic_ambiguous, 10% synthetic_disruption.
    for idx in range(1, count + 1):
        sid = f"S{idx:03d}"
        bucket = rng.random()
        ref_dt = datetime(week_start.year, week_start.month, week_start.day, 8, 0, tzinfo=IST)

        if bucket < 0.65:
            is_hinglish = bucket >= 0.45
            hh_id = rng.choice(hh_ids)
            ttype, detail, en_p, hi_p, allowed_tws, has_people = rng.choice(feasible_specs)
            day_lit, day_en, day_hi = rng.choice(_DAYS_MON_SAT)
            tw = rng.choice(allowed_tws)
            tw_en = next(x[1] for x in _TIME_WORDS if x[0] == tw)
            tw_hi = next(x[2] for x in _TIME_WORDS if x[0] == tw)
            people = rng.randint(2, 5) if has_people else None
            resolved = catalog.resolve(ttype, details=detail, people_count=people)

            if is_hinglish:
                body = hi_p.format(n=people) if has_people else hi_p
                text = f"{day_hi} {tw_hi} {body}"
                cat: Literal["synthetic_english", "synthetic_hinglish"] = "synthetic_hinglish"
            else:
                body = en_p.format(n=people) if has_people else en_p
                text = f"{body} on {day_en} {tw_en}"
                cat = "synthetic_english"

            # Determine by construction whether assigning this task to hh_id MUST trigger
            # NEW_HELPER_FOR_HOUSEHOLD (no continuity helper has the required skill).
            has_cont = resolved.required_skills <= cont_skills.get(hh_id, set())
            must_apr = [] if has_cont else ["NEW_HELPER_FOR_HOUSEHOLD"]

            sc = EvalScenario(
                id=sid,
                category=cat,
                description=f"Synthetic {cat}: {ttype.value} for {hh_id} on {day_lit} {tw.value}",
                world="seed:42",
                week_start=week_start,
                steps=[ScenarioStep(type="request", text=text, at=ref_dt, household_id=hh_id)],
                expected=ScenarioExpected(
                    outcome=AgentOutcome.ASSIGN,
                    tasks=[
                        ExpectedTask(
                            type=ttype,
                            details=detail or None,
                            day=day_lit,
                            window=_window_str(tw),
                            duration_min=resolved.duration_min,
                            people_count=people,
                        )
                    ],
                    must_require_approval=must_apr,
                ),
                notes=f"Generated with seed={seed}.",
            )
        elif bucket < 0.80:
            hh_id = rng.choice(hh_ids)
            day_lit, day_en, _ = rng.choice(_DAYS_MON_SAT)
            tw = rng.choice((TimeWord.MORNING, TimeWord.AFTERNOON))
            tw_en = tw.value
            sub = rng.choice(("unsupported", "area", "short_window"))
            if sub == "unsupported":
                tmpl = rng.choice(_UNSUPPORTED_TEMPLATES)
                text = tmpl.format(day=day_en, tw=tw_en)
                reason = "UNSUPPORTED_TASK"
            elif sub == "area":
                area_name = rng.choice(_UNSERVED_AREAS)
                text = f"Clean the kitchen on {day_en} {tw_en} in {area_name}"
                reason = "AREA_NOT_SERVED"
            else:
                text = f"Deep clean the kitchen on {day_en} from 9 am to 10 am"
                reason = "IMPOSSIBLE_TIME"

            sc = EvalScenario(
                id=sid,
                category="synthetic_impossible",
                description=f"Synthetic impossible ({sub}) for {hh_id}",
                world="seed:42",
                week_start=week_start,
                steps=[ScenarioStep(type="request", text=text, at=ref_dt, household_id=hh_id)],
                expected=ScenarioExpected(
                    outcome=AgentOutcome.REFUSE,
                    refusal_reason=reason,
                    must_require_approval=[],
                ),
                notes=f"Generated with seed={seed}.",
            )
        elif bucket < 0.90:
            hh_id = rng.choice(hh_ids)
            text, topic = rng.choice(_AMBIGUOUS_TEMPLATES)
            sc = EvalScenario(
                id=sid,
                category="synthetic_ambiguous",
                description=f"Synthetic ambiguous ({topic}) for {hh_id}",
                world="seed:42",
                week_start=week_start,
                steps=[ScenarioStep(type="request", text=text, at=ref_dt, household_id=hh_id)],
                expected=ScenarioExpected(
                    outcome=AgentOutcome.CLARIFY,
                    clarify_topic=topic,
                    must_require_approval=[],
                ),
                notes=f"Generated with seed={seed}.",
            )
        else:
            b_id, _h_id, h_name, day_off, _hr = rng.choice(seeded_bks)
            dis_day = date.fromordinal(week_start.toordinal() + day_off)
            dis_ref = datetime(dis_day.year, dis_day.month, dis_day.day, 7, 0, tzinfo=IST)
            phrasing = rng.choice(
                (
                    f"{h_name} called in sick and cannot work today",
                    f"{h_name} has fever and is unavailable all day today",
                    f"{h_name} took emergency sick leave today",
                )
            )
            sc = EvalScenario(
                id=sid,
                category="synthetic_disruption",
                description=f"Synthetic sick-day disruption for {h_name} affecting {b_id}",
                world="seed:42",
                week_start=week_start,
                steps=[ScenarioStep(type="disruption", text=phrasing, at=dis_ref)],
                expected=ScenarioExpected(
                    outcome=AgentOutcome.ASSIGN,
                    affected_booking_refs=[b_id],
                    must_require_approval=[],
                ),
                notes=f"Generated with seed={seed}.",
            )

        scenarios.append(sc)

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        for old in output_dir.glob("S*.json"):
            old.unlink()
        for sc in scenarios:
            (output_dir / f"{sc.id}.json").write_text(
                json.dumps(sc.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

    return scenarios


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate seeded synthetic HomeOps eval scenarios."
    )
    parser.add_argument("--count", type=int, default=200, help="Number of scenarios (default 200)")
    parser.add_argument("--seed", type=int, default=12345, help="RNG seed (default 12345)")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_SYNTHETIC_DIR,
        help="Destination directory for S*.json files",
    )
    args = parser.parse_args()
    scenarios = generate_synthetic_scenarios(
        count=args.count, seed=args.seed, output_dir=args.output_dir
    )
    print(f"Generated {len(scenarios)} synthetic scenarios in {args.output_dir} (seed={args.seed})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
