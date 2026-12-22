# Build Log

## 2026-12-14 — Phase 1: Skeleton, Domain Models, Catalog, and Seed World

### What was built
- Wrote down the project context, domain rules and engineering rules (domain rules are in `DOMAIN_RULES.md`).
- Scaffolded repository layout: `homeops/` (`models.py`, `db.py`, `catalog.py`, `seed.py`, `constraints.py` stub, `time_rules.py` stub, `llm/`, `agent/`), `evals/` (`scenarios/`, `results/`, `harness.py` stub), `api/`, `web/`, `prompts/`, `tests/`, `traces/` (gitignored).
- Added project tooling and infra: `pyproject.toml` (ruff, pytest, mypy strict), `Makefile` (`install`, `lint`, `typecheck`, `test`, `seed`, `db-up`), `docker-compose.yml` (PostgreSQL 16), `.env.example`, `.gitignore`, `.github/workflows/ci.yml`, and `README.md`.
- Implemented Pydantic v2 domain models in `homeops/models.py` using Python `StrEnum`, timezone-aware datetime validators, and interval order validation (`end > start`).
- Implemented matching SQLAlchemy 2.0 ORM tables in `homeops/db.py` with a `TZDateTime` type decorator for `Asia/Kolkata` round-trip fidelity in SQLite.
- Implemented `data/task_catalog.yaml` and `homeops/catalog.py` with detail-based overrides and `people_count` scaling.
- Implemented `homeops/seed.py` with `seed_world(session, week_start, seed=42)` and CLI summary output.
- Added unit tests in `tests/test_models.py`, `tests/test_catalog.py`, and `tests/test_seed.py` (9 tests passing).

### What was hard / gotchas
- SQLite strips timezone info on `DateTime` reads, which would break Pydantic's timezone-aware validation on round-trip; solved cleanly via `TZDateTime` converting to UTC on write and restoring `Asia/Kolkata` on read.
- Ruff `UP042` flagged `(str, Enum)` on Python 3.11+ target; switched all enums to `enum.StrEnum`.

## 2026-12-14 — Constraint Engine & Approval Policy

### What was built
- Implemented `homeops/constraints.py` as pure functions over `WorldState` and `Schedule` (Pydantic snapshots) with all 10 hard-constraint checks (`OVERLAP`, `TRAVEL_BUFFER`, `SKILL_MISMATCH`, `AREA_NOT_SERVED`, `OUTSIDE_WINDOW`, `OUTSIDE_WORKING_HOURS`, `DAILY_CAP_EXCEEDED`, `DURATION_MISMATCH`, `UNKNOWN_HELPER`, `UNKNOWN_TASK`) aggregated in `validate_schedule`.
- Implemented soft metrics (`continuity_rate`, `fairness`) and change analysis (`schedule_diff`, `churn`) ignoring cancelled bookings.
- Implemented `homeops/policy.py` with `approval_reasons(before_booking, after_booking, history)` and `schedule_approval_reasons(...)` enforcing all four `DOMAIN_RULES.md` approval gate rules (`HELPER_MOVED_HOUSEHOLD`, `TIME_SHIFT_OVER_2H`, `NEW_HELPER_FOR_HOUSEHOLD`, `TASK_DROPPED`).
- Added unit, boundary, and `hypothesis` property-based tests in `tests/test_constraints.py` and `tests/test_policy.py` with `pytest-cov` reporting.
- Added the "Constraint engine" section to `DECISIONS.md`.

### What was hard / gotchas
- Midnight boundary checks require comparing IST calendar dates (`start_ist.date() != end_ist.date()`) in addition to `.time()` bounds; otherwise an overnight booking (e.g. `20:00` Mon to `09:00` Tue) can falsely appear inside `08:00–20:00` working hours.
- Overlap detection must check beyond immediately adjacent sorted pairs so a long booking spanning multiple shorter bookings reports every overlapping pair (verified against a brute-force pairwise oracle via `hypothesis`).

## 2026-12-14 — Time Rules & Rules-Only Baseline

### What was built
- Implemented `homeops/time_rules.py` with `TimeWord`, `TaskIntent`, `WindowTooShortError` (`WINDOW_TOO_SHORT`), and `expand_intent(intent, week_start, catalog)`.
- Implemented `homeops/baseline/parser.py` (English keyword/regex parser, no `CLARIFY`, returns `REFUSE` with `UNPARSEABLE` on Hinglish/ambiguous/unrecognized input).
- Implemented `homeops/baseline/assigner.py` (greedy assigner ordering helpers by continuity then lowest booked minutes, scanning 30-min steps, and delegating 100% of feasibility validation to `homeops.constraints.validate_schedule`).
- Implemented `homeops/baseline/pipeline.py` exposing `run_baseline(request_text, world, week_start) -> AgentResult` with `policy.py` approval checks and outbox messages.
- Added unit and end-to-end tests in `tests/test_time_rules.py` and `tests/test_baseline.py` and documented baseline limitations in `DECISIONS.md`.

### What was hard / gotchas
- Clause splitting on commas needed special handling so comma-separated day lists (`"Mon, Wed and Fri"`) stay attached to their task while multi-task requests (`"Deep clean..., laundry..., cook..."`) split cleanly without silently swallowing unrecognized tasks.
- Clauses like `"laundry Tuesdays and Fridays"` omit a time-of-day word while still being unambiguous day-level requests; mapping them to the full `08:00–21:00` service window while refusing Hinglish/ambiguous phrasing (`"sometime"`, `"subah"`) kept the baseline fair without guessing.

## 2026-12-14 — Local LLM Layer, Request Understanding & Tool-Calling Quality Ladder

### What was built
- Added `config/llm.yaml` (Qwen3 8B model tag, `num_ctx: 8192`, Qwen3 recommended sampling for thinking vs non-thinking, `keep_alive: "15m"`, `max_retries: 1`) and `README.md` "Run locally" instructions.
- Implemented `homeops/llm/client.py` with `LLMClient` protocol (`structured`, `tool_call`), `OllamaClient`, `OpenAICompatClient`, `FakeLLMClient` (fixture replay & scripted responses), `CallStats`, `RECORD=1` fixture recording, and `ContextBudgetWarning` token-budget checks.
- Implemented `data/glossary.yaml`, `prompts/understand_plain.md`, `prompts/understand_v1.md` (6 non-overlapping examples + data-not-instructions injection rule), and `homeops/agent/understand.py` (`understand_request` with discriminated union `UnderstandResponse`, glossary normalization, relative-day resolution, deduplication, invention check, repair retry, and `expand_intent` validation).
- Built 25 probes in `evals/probes/understand.jsonl`, benchmarked `L0–L5` (3 runs each) with `scripts/tool_quality.py` writing `evals/results/ladder.json` and `evals/results/ladder.md`, and added `scripts/try_understand.py`.
- Added offline `FakeLLMClient` unit tests in `tests/test_understand.py` (46 total tests passing with Ollama stopped).

### What was hard / gotchas
- Initial live smoke tests on Qwen3 8B revealed two small-model quirks: hallucinating small integers for optional `duration_override` (e.g. `2` min) and guessing `days: ["daily"]` on `"cook dinner sometime"`. Tightening `prompts/understand_v1.md` rules and stripping ungrounded `duration_override` in code fixed both immediately.
- Thinking mode (`L5`) was 6.8× slower at p50 (23.4× at p95) and *reduced* action accuracy (93.3% vs 100.0%) and intent F1 (88.9% vs 100.0%) compared to `L4` (`think: false`), confirming why thinking mode must be measured per step rather than assumed.
- Adding per-level checkpointing to `scripts/tool_quality.py` proved essential during long local benchmark runs.

## 2026-12-14 — Assignment Agent, Approvals, Outbox, and End-to-End Pipeline

### What was built
- Updated `config/llm.yaml` and `homeops/llm/client.py` with `tool_mode` (`prefetch` default, `native` comparison) and multi-turn `tool_calls` message support.
- Implemented Pydantic tools `find_available_helpers` (committed bookings only, delegating to `validate_schedule`) and `get_household_history` in `homeops/agent/tools.py`.
- Implemented `prompts/assign_v1.md` and `homeops/agent/assign.py` supporting both `prefetch` (top-5 candidates, short IDs `T#`/`H#`/`S#`, unoffered-ID rejection) and `native` (hard cap of 8 tool calls ending in `propose_assignments`), with a 3-round validator loop (`use_validator=True`) that commits only the valid subset and refuses the rest with `NO_VALID_ASSIGNMENT`, plus `use_validator=False` ablation mode.
- Implemented `homeops/agent/approvals.py` (`apply_approval_gate`, `approve`, `reject` with DB re-validation before commit) and `homeops/agent/outbox.py` + `prompts/outbox_v1.md` (`generate_outbox_messages`, `check_message_facts`, and deterministic template fallback).
- Implemented `homeops/agent/pipeline.py` (`run_agent`: `understand -> expand -> assign -> approvals -> outbox`), atomic single-transaction DB writes, and per-run `traces/<trace_id>.json` telemetry.
- Added 9 offline `FakeLLMClient` tests in `tests/test_assign_agent.py` (55 total tests passing with Ollama stopped).

### What was hard / gotchas
- Keeping `native` tool mode strictly under the 8-tool-call hard cap on an 8-task request requires cleanly exiting the tool loop at 8 calls and collecting the final structured proposal from gathered tool outputs rather than looping indefinitely.
- Fact-checking WhatsApp outbox summaries for both helper names (including disambiguating `Priya S` vs `Priya K`), weekday ranges (`Mon-Fri` vs individual days), and 12h/24h times required masking 12h times before 24h regex scanning so `09:00 am` isn't double-counted.

## 2026-12-15 — Disruption Handling & Minimal-Churn Rescheduling

### What was built
- Added `RelativeDayToken`, `TimeScope`, and `resolve_disruption_interval()` to `homeops/time_rules.py` so all disruption calendar arithmetic stays centralized in `time_rules.py`.
- Added `idempotency_hash` column (indexed) to `DisruptionRow` in `homeops/db.py` and `disruption: {think: false}` in `config/llm.yaml`.
- Created `prompts/disruption_v1.md` and `prompts/disruption_outbox_v1.md` and implemented `homeops/agent/disruption.py`:
  - `parse_disruption(text, world, reference_time, client)` with ONE structured LLM call, deterministic roster name resolution (`"Priya"` -> `CLARIFY`), and 1-retry schema repair.
  - Pure `affected_bookings(disruption, schedule)` supporting `helper_unavailable`, `household_cancel`, `helper_late`, and `household_add`.
  - `reschedule(disruption, world, schedule, client)` freezing all unaffected bookings, searching `(a) continuity same-time -> (b) any valid same-time -> (c) valid in-window shift -> (d) honest drop with TASK_DROPPED approval`, enforcing `validate_schedule() == []` and `churn == 0`, generating fact-checked English/Hinglish outbox messages only for affected households, and enforcing `(kind, helper, household, range)` hash idempotency.
- Added `scripts/demo_sick_day.py` and offline `FakeLLMClient` unit tests in `tests/test_disruption.py`.

### What was hard / gotchas
- Disruption outbox messages naturally mention the unavailable helper alongside the replacement helper (e.g., `"Priya S aaj nahi aa payengi. ..."`), which would trip `check_message_facts`'s unbooked-helper check unless `allowed_mentioned_helper_ids={disruption.helper_id}` is explicitly permitted while still rejecting any unrelated third helper.
- For `helper_late`, clamping `affected_bookings` to only the helper's next overlapping booking ensures a 30-minute morning delay never churns an afternoon booking at another home unless the shift would violate travel buffer (which `validate_schedule` catches automatically).

## 2026-12-15 — Evaluation Harness, 30 Golden Scenarios, Synthetic Suite & Checker Audit

### What was built
- Created Pydantic v2 evaluation schemas (`EvalScenario`, `InlineWorldSpec`, `ScenarioExpected`, `EvalRunConfig`, `ScenarioRunRecord`) in `evals/schema.py`.
- Added 30 golden scenarios, written by me, in `evals/scenarios/golden/G01.json..G30.json` (7 normal English, 4 Hinglish, 4 conflicting, 4 impossible, 3 ambiguous, 5 disruptions, 2 approval-required, 1 prompt injection) with zero duplication against Phase 3 probes or prompt examples.
- Built `evals/generate.py` for deterministic generation of 200 synthetic scenarios in `evals/scenarios/synthetic/` with ground-truth outcomes, tasks, approvals, and affected booking refs known by construction.
- Implemented `evals/harness.py` supporting `rules_only`, `llm_agent` (validator OFF), `llm_validator` (prefetch), `llm_validator_native` (native), `llm_validator_think` (thinking ON), and optional `OpenAICompatClient` comparison, computing mean ± std across `k` runs for all required metrics and writing `config.json`, incremental `raw.jsonl`, `summary.json`, `results.md`, and `failures.md` with `--resume`, `EVAL_MAX_MINUTES`, and ETA progress.
- Added checker audit scripts (`scripts/sample_for_review.py`, `scripts/checker_agreement.py`), README auto-injection (`scripts/update_readme_tables.py`), Make targets (`eval-golden`, `eval-synthetic`, `eval-all`, `results-table`, `ladder-table`), and offline tests in `tests/test_evals.py`.

### What was hard / gotchas
- Auditing `seed=42` assignment history before finalizing golden approval expectations caught two scenarios (`G09`, `G10`) where the chosen household had no prior cook/deep-cleaner history and would legitimately trigger `NEW_HELPER_FOR_HOUSEHOLD`; aligning the households to match true continuity kept golden approval ground truth exact without running the system.
- Separating `llm_agent` (validator OFF) from `llm_validator` (validator ON) cleanly required controlled inline conflict scenarios (`G12`–`G15`, especially `G15`'s single-helper same-slot double-booking trap) so the harness measures real double-booking rates rather than only easy unconstrained cases.

## 2026-12-15 — FastAPI Backend, Web Console, Mobile App, Docker & Playwright

### What was built
- Built the FastAPI backend in `api/main.py`, `api/schemas.py`, and `api/demo_client.py` exposing `POST /requests`, `GET /schedule`, `POST /disruptions`, `GET /approvals`, `POST /approvals/{id}/approve`, `POST /approvals/{id}/reject`, `GET /outbox`, `POST /demo/reset` (`DEMO_MODE=1` only), and `GET /health`, with origin-restricted CORS, sliding-window POST rate limiting, OpenAPI docs, and saved example answers for the scripted demo in `tests/fixtures/llm/demo_replay.json`.
- Built the single-page three-panel React + TypeScript + Vite console in `web/` (Household panel, weekly Schedule grid with household colors, striped `pending_approval`, highlighted changed bookings, and `churn: 0` badge, Ops panel with disruptions, plain-English approval queue, and outbox feed, plus the `"Play demo"` scripted story button and `"thinking..."` indicator).
- Built the two-screen Expo React Native TypeScript app in `mobile/` (`HouseholdScreen` and `OpsScreen`).
- Added `Dockerfile.api`, `web/Dockerfile`, updated `docker-compose.yml` (Postgres + API + Web reaching Ollama via `host.docker.internal`), and added Render (`DEMO_MODE=1`) + Vercel deploy notes in `README.md`.
- Added offline API tests in `tests/test_api.py` and a Playwright E2E smoke test in `web/tests/demo.spec.ts`.

### What was hard / gotchas
- Vite's `import.meta.env` type requires `src/vite-env.d.ts` (`/// <reference types="vite/client" />`) under strict TypeScript (`tsc -b`).
- Running `FastAPI` + `SQLite` in Playwright E2E requires `check_same_thread=False` on the SQLite engine when FastAPI serves concurrent requests across worker threads.

## 2026-12-15 — OR-Tools CP-SAT Solver & `llm_solver` Eval Variant

### What was built
- Added `ortools>=9.10,<10.0` to `pyproject.toml` and implemented `homeops/solver/cpsat.py` (`assign_with_solver`, `SolverResult`, `SolverConstraintDisagreementError`) modeling 30-minute `(helper, start slot)` choices or unassigned tasks, mirroring every hard constraint in `homeops/constraints.py` (skills, area, window, IST working hours, exact duration, non-overlap, 0/30/45-min travel buffers, daily cap) with strict lexicographic priority weights (assigned tasks > continuity > fairness/min-max helper load > earlier starts) and mandatory post-solve `validate_schedule()` verification.
- Wired `assigner="solver"` into `homeops/agent/pipeline.py` (reusing Phase 4 approval gate and outbox), optional `use_solver=True` disruption rescheduling (with unaffected bookings fixed as constants and original start slots preferred) into `homeops/agent/disruption.py`, and the `llm_solver` variant into `evals/harness.py`.
- Added offline solver unit & stress tests in `tests/test_solver.py` covering the seeded world, 50 synthetic scenarios, deliberately infeasible cases, travel buffers & lexicographic priorities, `FakeLLMClient` pipeline/harness execution, and a contention disruption comparison against Phase 5's ordered greedy strategy.
- Ran `eval-golden` (`k=3`) including `llm_solver` (`evals/results/golden_k3/results.md`), regenerated `README.md` via `make results-table`, and added the "Solver vs agent" analysis to `DECISIONS.md`.

### What was hard / gotchas
- `ortools==9.15` pulled `numpy==2.5`, whose `.pyi` stubs use Python 3.12 `type` statements; aligned `[tool.mypy] python_version = "3.12"` with the project's `.venv` Python 3.12 while keeping Ruff's `target-version = "py311"`.
- Lexicographic weights in CP-SAT must stay well below `int64` limits while strictly preserving priority order across variable task counts and window lengths; computing tight dynamic upper bounds (`max_early_sum`, `max_load_ub`) prevented overflow while keeping priorities exact.
- Scoping CP-SAT's `max_load` fairness variable strictly to helpers with feasible candidate variables prevents high pre-existing loads on unrelated helpers from masking fairness trade-offs among the helpers actually competing for the current tasks.


## 2026-12-15 — Phase 9: README, Number Tracer and Demo

### What was built
- Ran the golden suite at k=5 (`golden_k5`, 780 records, `2026-12-15` 17:40 to 21:58 IST) and regenerated the README results and ladder tables with `make results-table ladder-table`. `make eval-golden` now runs k=5 with that run id.
- Added `scripts/trace_numbers.py` and `make trace-numbers`, and a CI step that runs it. It matches every number in `README.md` and `docs/*.md` to `evals/results/` (summary, ladder, config, raw records) or a labelled config value, checks that the generated README blocks equal their source files, and exits 1 on anything untraced.
- Rewrote `README.md`.

### What was hard / gotchas
- The first tracer matched too loosely (for example `100.0%` matched a `runs_completed` value of 1). It now matches percentages only to percentage metrics, small bare integers only to counts and config values, and skips per-probe raw values. Changing a README number by 0.1 now fails the trace (checked on a scratch copy for four edits).
- The thinking variant had 19 `ReadTimeout` records out of 150, which is 19 of its 21 failures, so its lower score is mostly a client timeout effect.
- Checker agreement was `null` when the README was first written. The human review was done later in this phase (see the checker audit below).
- Playwright's bundled ffmpeg cannot write GIFs, so `docs/demo.gif` was made later with a full ffmpeg install.
- No agent, prompt, constraint or eval code was changed in this phase.
- Checker audit (10 outputs from `golden_k5`, five passes and five failures, reviewed by hand and not blind): agreement 90.0% (9/10), Cohen's kappa 0.80. The one disagreement was G26 (household cancellation message). See `docs/KNOWN_ISSUES.md`.
- `scripts/demo_sick_day.py` now supports `DEMO_MODE=1`, which uses scripted answers and gives identical output on repeat runs.
- Result files had the local project path replaced with relative paths before the first git commit.

### Fixes after the pre-push audit (2026-12-15)
- Corrected the thinking-mode claim: the golden run shows it was too slow for the 120-second timeout, not that it was less accurate.
- Relabelled `DEMO_MODE` as scripted. Earlier text called it a replay of recorded Qwen3 responses, but assignments and messages are built in code, and the saved parsing answers do not fully match what the live model returns.
- `make eval-golden` no longer writes into the published `golden_k5` folder. Scripts now pick the latest run by `completed_at`, not by file time, which git does not keep.
- Fixed the README run steps, and re-recorded `docs/demo.gif` (with `web/scripts/record_demo.mjs`) so each step is visible.
- No agent, prompt, constraint or eval harness code was changed, and no eval was re-run.
