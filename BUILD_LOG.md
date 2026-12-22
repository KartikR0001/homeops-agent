# Build log

Short notes per phase: what went in, and what was awkward. Reasons for design choices are in
[DECISIONS.md](DECISIONS.md).

## 2026-12-14: Skeleton, models, seed world

Repo layout, tooling (ruff, mypy strict, pytest, CI), Pydantic models, matching SQLAlchemy
tables, the task catalog, and a seeded week with 10 helpers and 8 households. The domain rules
are written down in [DOMAIN_RULES.md](DOMAIN_RULES.md).

- SQLite drops the timezone when it reads a `DateTime` back, so loaded rows failed Pydantic's
  timezone check. `TZDateTime` in `homeops/db.py` stores UTC and restores `Asia/Kolkata`.
- Ruff's `UP042` rejects `(str, Enum)` on 3.11+, so all enums are `StrEnum`.

## 2026-12-14: Constraints and approval rules

`homeops/constraints.py` has the 10 hard checks, continuity and fairness metrics, and the
schedule diff. `homeops/policy.py` has the four approval rules. Both have boundary tests, and
the constraints also have `hypothesis` tests.

- Comparing only clock times lets a booking from 20:00 Monday to 09:00 Tuesday pass as inside
  08:00-20:00. The check compares IST dates as well.
- Checking only neighbouring bookings misses overlaps when one long booking spans several short
  ones. The property test compares against a brute-force pairwise check.

## 2026-12-14: Time rules and the rules-only baseline

`homeops/time_rules.py` turns "Tuesday morning" into dated tasks. The baseline is a keyword
parser plus a greedy assigner, there to show what the LLM adds.

- Splitting on commas broke "Mon, Wed and Fri". Day lists now stay attached to their task.
- "Laundry Tuesdays and Fridays" has no time of day but is clear enough, so the baseline uses
  the full 08:00-21:00 window. It refuses "sometime" and Hinglish.

## 2026-12-14: LLM client and request understanding

Ollama client with schema-constrained output, a fake client for tests, the Hinglish glossary,
the understand prompt, and a 25-probe ladder to see which additions help
(`evals/results/ladder.md`).

- Qwen3 8B filled the optional `duration_override` with small numbers like 2, and read "cook
  dinner sometime" as daily. Tighter prompt rules plus stripping overrides that have no duration
  in the text fixed both.
- Thinking mode was slower and scored lower on the probes, so it stays off here.
- The ladder takes long enough that `scripts/tool_quality.py` saves after each level.

## 2026-12-14: Assignment, approvals, outbox

The full pipeline: understand, expand, assign, approve, write messages. Assignment has a
`prefetch` mode (one call with a candidate table) and a `native` tool-calling mode for
comparison. The validator sends violations back for up to 3 rounds.

- Native mode can use up its 8 tool calls on an 8-task request. The loop stops there and asks
  for a final proposal from what it has.
- The message check has to tell `Priya S` from `Priya K`, handle "Mon-Fri", and not count
  "09:00 am" as both a 12-hour and a 24-hour time.

## 2026-12-15: Disruptions

Sick helpers, late helpers, cancellations and added visits. Unaffected bookings are frozen and
only the affected ones move. A repeated report does nothing the second time.
`scripts/demo_sick_day.py` walks through one case.

- A sick-day message names the absent helper, who is no longer on the booking, so the fact check
  rejected it. That one helper is now allowed; any other unbooked name still fails.
- For a late helper, only the next overlapping booking counts as affected. Otherwise a 30-minute
  delay in the morning would disturb the afternoon.

## 2026-12-15: Eval harness

30 golden scenarios written by me, a generator for 200 synthetic ones, and a harness that runs
each variant k times and can resume. Two scripts support a manual audit of the checker.

- G09 and G10 used households with no history for the needed skill, so a new-helper approval
  would have been correct. I changed the households to match the seed history.
- Easy scenarios never show a double-booking. G12-G15 are built to conflict, so turning the
  validator off has a visible effect.

## 2026-12-15: API, web, mobile

FastAPI backend, React console, a two-screen Expo app, Dockerfiles, API tests and one Playwright
test.

- `import.meta.env` needs `src/vite-env.d.ts` under strict TypeScript.
- SQLite needs `check_same_thread=False` because FastAPI serves requests from several threads.

## 2026-12-15: CP-SAT solver

`homeops/solver/cpsat.py` assigns helpers with OR-Tools in place of the LLM call. Every result
still goes through `validate_schedule()`. Added as the `llm_solver` eval variant and as an option
for disruptions, then ran the golden suite at k=3.

- `ortools` 9.15 pulled in a `numpy` whose stubs use Python 3.12 syntax, so mypy targets 3.12
  while ruff stays on 3.11.
- The objective is a weighted sum that has to keep a strict priority order without overflowing
  `int64`. The weights come from bounds computed per problem.
- The fairness term covers only helpers who could take one of the tasks. Otherwise a busy,
  unrelated helper hides the difference.

## 2026-12-15: README, number tracer, demo

Ran the golden suite at k=5 (`golden_k5`, 780 records, 17:40 to 21:58 IST) and wrote the README
from it. `scripts/trace_numbers.py` fails CI when a number in the README or `docs/` has no source
in `evals/results/`.

- The first tracer matched too loosely: 100.0% matched a run count of 1. Percentages now match
  only percentage metrics.
- 19 of the 150 thinking-mode records timed out, and those are 19 of its 21 failures. The run
  shows it was too slow for the 120-second timeout, not that it is less accurate. I corrected the
  README on this.
- I reviewed 10 outputs by hand and agreed with the checker on 9. The exception was G26, a
  cancellation message that reads like a service failure.
- `DEMO_MODE` was first described as a replay of recorded model answers. It is scripted, and the
  docs now say so.
- `make eval-golden` used to write into the published run folder. It now makes a new one.
- Local paths were removed from the result files by hand before the first commit.
- No agent, prompt, constraint or eval code changed in this phase.
