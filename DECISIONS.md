# Design Decisions

## 2026-12-14 — Phase 1: Domain Models, Catalog, and Seed World

### 1. `Skill` enum aligns 1-to-1 with `TaskType`
- **Decision**: Use the same 6 canonical values (`cleaning`, `deep_cleaning`, `laundry`, `ironing`, `cooking`, `dishwashing`) for both `Skill` and `TaskType`.
- **Reason**: Keeps constraint checks (`task.required_skills <= helper.skills`) simple and avoids an extra mapping layer.

### 2. `Area` enum includes `BTM Layout` with no seeded helpers
- **Decision**: Define `HSR Layout`, `Koramangala`, and `BTM Layout` in `Area`, while seeding helpers only in `HSR Layout` and `Koramangala`.
- **Reason**: Matches the Bengaluru scope in `DOMAIN_RULES.md` and allows deterministic testing of `REFUSE` outcomes when a request arrives from an unserved area (`BTM Layout`).

### 3. `TZDateTime` SQLAlchemy `TypeDecorator` for SQLite/Postgres parity
- **Decision**: Store all datetimes in UTC via a custom `TZDateTime` `TypeDecorator` and restore them with `Asia/Kolkata` (`IST`) tzinfo on read.
- **Reason**: SQLite strips timezone offsets from `DateTime` columns on read; restoring `IST` in the type layer guarantees every loaded `Task`, `Booking`, `Disruption`, and `OutboxMessage` passes Pydantic's timezone-aware validator.

### 4. Task catalog durations and people-count scaling (`data/task_catalog.yaml`)
- **Decision**:
  - `cleaning`: 60 min default (`living_room`: 45 min, `daily`/`bathroom`: 60 min, `full_home`: 120 min) — reflects a standard Bengaluru 1–2 BHK daily sweep/mop vs full-home clean.
  - `deep_cleaning`: 180 min default / `kitchen`, 120 min `bathroom`, 240 min `full_home` — degreasing, chimney/tile scrubbing, and cabinet detailing require ~3 hours for a kitchen.
  - `laundry`: 60 min — washing/hanging/folding a household load.
  - `ironing`: 45 min default (`weekly_clothes`: 60 min) — pressing a typical mid-week or weekly batch.
  - `cooking`: 60 min base for up to 2 people + 10 min per person above 2 for `lunch`/`dinner` (45 min + 5 min per extra person for `breakfast`) — accounts for extra prep, rotis/rice volume, and counter cleanup.
  - `dishwashing`: 30 min — single post-meal sink load.
- **Reason**: Realistic, deterministic durations prevent the LLM from inventing arbitrary task lengths and keep scheduling constraints grounded.

### 5. Deterministic seed world (`homeops/seed.py`)
- **Decision**: `seed_world(session, week_start, seed=42)` builds 10 helpers (including `Priya S` and `Priya K`, and 2 helpers serving both HSR Layout and Koramangala), 8 households (4 per area), anchor + RNG assignment history, and 6 initial bookings without ever calling `datetime.now()`.
- **Reason**: Two helpers named Priya enable name-ambiguity tests; two cross-area helpers enable 45-min travel-buffer tests; passing `week_start` explicitly keeps all tests and evals reproducible.

## 2026-12-14 — Constraint engine (`homeops/constraints.py` & `homeops/policy.py`)

### 6. Why constraints and approval gates are pure Python code, not prompts
- **Decision**: Implement all 10 hard scheduling constraints, soft metrics (`continuity_rate`, `fairness`), change analysis (`schedule_diff`, `churn`), and human-approval rules (`approval_reasons`) as pure, side-effect-free Python functions operating on Pydantic snapshots (`WorldState`, `Schedule`).
- **Reason**: A small local model (Qwen3 8B) is good at intent parsing and proposing candidate assignments, but unreliable at arithmetic, interval overlap checks, timezone/midnight boundaries, travel buffers, and strict daily caps. Putting hard constraints and approval policy in deterministic code guarantees zero silent constraint violations ("the LLM proposes, code decides") and makes every rule unit-testable and property-tested with `hypothesis`.

### 7. Single source of truth shared by validator and eval checker
- **Decision**: Both the runtime agent validator and the evaluation harness (`evals/harness.py`) import `validate_schedule`, `continuity_rate`, `fairness`, `churn`, and `approval_reasons` directly from `homeops/constraints.py` and `homeops/policy.py`. Constraint logic is never duplicated in `evals/`.
- **Reason**: Sharing one implementation eliminates drift between what the agent considers valid and what the eval suite grades as valid, so reported eval metrics are guaranteed to measure the exact same invariants enforced at runtime.

### 8. Midnight handling, travel buffers, and fairness ratio edge cases
- **Decision**: Convert booking endpoints to `Asia/Kolkata` (`IST`) before evaluating working hours and split daily-cap durations across IST midnight boundaries; require 0 min buffer for consecutive bookings in the same home, 30 min same area, and 45 min different areas; return `max_min_ratio = None` in `FairnessMetrics` when an eligible helper has 0 booked minutes while another has >0 (and `1.0` when all eligible helpers are at 0).
- **Reason**: Exact `timedelta` comparisons avoid floating-point rounding bugs at boundaries (30 vs 29 min, 360 vs 361 min, 2h vs 2h 01m), and returning `None` instead of `float("inf")` keeps Pydantic JSON serialization standards-compliant.

## 2026-12-14 — Time Expansion & Rules-Only Baseline

### 9. Deterministic `TaskIntent` expansion (`homeops/time_rules.py`)
- **Decision**: Separate intent extraction (`TaskIntent`) from calendar math (`expand_intent(intent, week_start, catalog)`). `expand_intent` enforces a Monday `week_start`, maps fixed `DOMAIN_RULES.md` time words (`morning` 08:00–12:00, `afternoon` 12:00–16:00, `evening` 17:00–21:00) and weekday/recurrence tokens into `Asia/Kolkata` dated `Task`s for that single week only, and raises typed `WindowTooShortError` (`code="WINDOW_TOO_SHORT"`) when the window is shorter than the resolved task duration.
- **Reason**: Keeps date arithmetic out of both the rules parser and the upcoming small LLM (Qwen3 8B), preventing calendar hallucinations and rejecting impossible windows before scheduling.

### 10. Rules-only baseline scope and known limitations (`homeops/baseline/`)
- **Decision**: Build a fair, keyword+regex English parser (`parser.py`) paired with a greedy assigner (`assigner.py`) that strictly delegates all feasibility checks to `homeops.constraints.validate_schedule()`, wrapped in `run_baseline(...) -> AgentResult`. When a clause has explicit days but no time-of-day or meal keyword (e.g. `"laundry Tuesdays and Fridays"`), the parser uses the full `DOMAIN_RULES.md` service window (`08:00–21:00`); meal keywords imply their standard window (`breakfast` -> morning, `lunch` -> afternoon, `dinner` -> evening).
- **What the baseline cannot handle (intentionally, to measure real LLM value in evals)**:
  - **Hinglish & code-mixed requests** (e.g. `"Kal subah kitchen safai karna hai"`, `"shaam ko 4 logon ka khana"`): rejected as `UNPARSEABLE`.
  - **Ambiguity / clarification** (e.g. `"cook dinner sometime"`, `"clean whenever free"`, missing day specifiers): baseline has no `CLARIFY` path and refuses with `UNPARSEABLE`.
  - **Unusual or indirect English phrasing** (e.g. `"the stove is greasy after the party, send someone before guests arrive Saturday"`, relative phrasing without canonical task/day keywords, or mid-week disruption utterances like `"Priya called in sick"`): rejected as `UNPARSEABLE`.
  - **Global schedule optimization / backtracking**: the greedy assigner places tasks in earliest-window order without backtracking, so tight multi-task schedules that require swapping an earlier choice can return `NO_FEASIBLE_HELPER`.

## 2026-12-14 — Local LLM Layer & Request Understanding (`qwen3:8b`)

### 11. Default understanding configuration chosen from ladder measurements (`evals/results/ladder.json`)
- **Decision**: Use **`L4`** (`qwen3:8b` Q4_K_M, `think: false` for `understand`, `num_ctx: 8192`, `keep_alive: "15m"`, non-thinking Qwen3 sampling `temperature: 0.7, top_p: 0.8, top_k: 20`, JSON-schema constrained `UnderstandResponse` discriminated union, Hinglish glossary pre-processing, 6 few-shot examples in `prompts/understand_v1.md`, `max_retries: 1` validation repair, and deterministic invention check).
- **Evidence** (from `evals/results/ladder.json`, 25 probes × 3 runs each):
  - `L0` (native tool calling, plain prompt): 92.0% valid 1st try, 68.0% correct action, 27.8% intent F1, 1815 ms p50.
  - `L1` (+ structured JSON schema, plain prompt): 84.0% valid 1st try, 62.7% correct action, 19.4% intent F1 (without examples, the model occasionally set both `time_word` and explicit `start_time`/`end_time`, failing Pydantic validation).
  - `L2` (+ Hinglish glossary pre-processing): intent F1 jumped from 19.4% to 35.6% (+16.2 pp).
  - `L3` (+ 6 few-shot examples in `prompts/understand_v1.md`): jumped to 100.0% valid 1st try, 100.0% correct action, 100.0% intent F1, 0.0% invented rate, 2025 ms p50 / 3443 ms p95.
  - `L4` (+ repair retry & invention check): maintained 100.0% valid 1st try, 100.0% correct action, 100.0% intent F1, 0.0% invented rate, 1992 ms p50 / 3460 ms p95 while adding safety nets against rare malformed or hallucinated outputs.
  - `L5` (+ thinking mode on, `temperature: 0.6, top_p: 0.95, top_k: 20`): **regressed** to 93.3% correct action (-6.7 pp) and 88.9% intent F1 (-11.1 pp) while inflating latency to 13,485 ms p50 (**6.8× slower**) and 81,025 ms p95 (**23.4× slower**).
  - `L6` (`qwen3:8b-q8_0`): skipped locally because the 8.9 GB download stalled at ~2.9 MB/s and `qwen3:8b` Q4_K_M already achieved 100% across all 3 runs at `L4`.
- **Reason**: Structured schema + glossary + compact few-shot examples + deterministic post-processing give maximum reliability at ~2.0 s median latency, whereas enabling thinking mode on this short extraction task adds massive latency and hurts accuracy.

### 12. Deterministic post-processing guardrails on small-model output
- **Decision**: Strip `duration_override` in code when no explicit duration expression (`hours`/`mins`/`ghante`) appears in the household text, deduplicate identical `TaskIntent`s, verify every emitted `TaskType` against `data/glossary.yaml` evidence keywords (re-asking once, then `CLARIFY` if still ungrounded), and reject `WINDOW_TOO_SHORT` via `expand_intent()`.
- **Reason**: During live smoke testing on Qwen3 8B, constrained decoding occasionally emitted spurious small integers (e.g., `duration_override: 2`) for optional numeric fields; deterministic code guardrails prevent silent corruption without adding LLM calls.

## 2026-12-14 — Assignment Agent, Approval Gate, and Verified Outbox

### 13. `find_available_helpers` checks committed bookings only (`homeops/agent/tools.py`)
- **Decision**: `find_available_helpers(task_id)` filters candidates and 30-minute free slots via `homeops.constraints.validate_schedule()` against **committed** bookings only, ignoring other tasks being assigned within the same in-flight run.
- **Reason**: Keeps tool calls stateless, parallelizable, and faithful to the "LLM proposes, code decides" architecture. Because the model can still double-book a helper (or violate travel buffers / daily caps) across multiple tasks in its own plan, the validator loop (`use_validator=True`) is genuinely tested and the `use_validator=False` ablation measures real intra-plan violation rates.

### 14. Default `tool_mode: "prefetch"` in `config/llm.yaml` (with `"native"` for comparison)
- **Decision**: Support both `prefetch` (code prefetches top-5 ranked candidates per task and sends a compact `T#`/`H#`/`S#` table to one structured call) and `native` (multi-turn native tool calling with `find_available_helpers`, `get_household_history`, `propose_assignments`, hard-capped at 8 tool calls per run). Default to `prefetch` until Phase 6 evals compare both modes.
- **Reason**: On multi-task requests (e.g., 8 tasks in the main example), `native` mode hits the 8-call cap querying individual tasks and multiplies latency/prompt tokens across turns, whereas `prefetch` solves all tasks in one structured call with strict short-ID whitelisting.

### 15. Deterministic outbox fact-checking and template fallback (`homeops/agent/outbox.py`)
- **Decision**: Generate WhatsApp-style outbox notifications in non-thinking mode (`think: false`), then run `check_message_facts(message, bookings, world)` verifying every helper name, weekday, and time against the committed bookings; fall back to a deterministic English/Hinglish template on any mismatch and record fallback counts in `traces/<trace_id>.json`.
- **Reason**: Small 8B models occasionally hallucinate a time or helper name when summarizing 6–8 bookings; deterministic verification prevents wrong customer notifications while preserving natural phrasing whenever accurate.

## 2026-12-15 — Disruption Handling, Minimal-Churn Rescheduling & Idempotency

### 16. Deterministic name resolution and time-range computation for disruptions (`homeops/agent/disruption.py`, `homeops/time_rules.py`)
- **Decision**: Parse disruption reports with ONE JSON-schema constrained LLM call (`think: false`, matching the Phase 3 ladder winner) returning raw `helper_name`/`household_name` strings and relative day tokens (`today`, `tomorrow`, `day_after_tomorrow`, weekdays) plus `time_scope` (`full_day`, `morning`, `afternoon`, `evening`, `explicit`). Resolve helper/household names deterministically against `WorldState` (returning `CLARIFY` whenever multiple roster entries match, e.g., `"Priya"` -> `Priya S`, `Priya K`) and compute all timezone-aware `Asia/Kolkata` intervals in `homeops/time_rules.py:resolve_disruption_interval()`.
- **Reason**: Keeps calendar math and roster disambiguation out of Qwen3 8B so the agent never guesses between two Priyas or miscomputes dates.

### 17. Frozen-booking solver with mandatory zero-churn assertion and hash idempotency
- **Decision**: `affected_bookings(disruption, schedule)` isolates only the impacted booking IDs (for `helper_late`, only the helper's next overlapping booking). `reschedule()` freezes all unaffected bookings verbatim, solves only affected bookings in strict `(a) continuity same-time -> (b) any valid same-time -> (c) valid in-window shift -> (d) honest drop with TASK_DROPPED approval` order using `validate_schedule()` (always ON), asserts `churn(before, after, affected) == 0` before committing, notifies only affected households with `check_message_facts(..., allowed_mentioned_helper_ids={disruption.helper_id})`, and deduplicates duplicate replays via a SHA-256 `idempotency_hash` of `(kind, helper_id, household_id, start, end)` persisted on `DisruptionRow`.
- **Reason**: Freezing unaffected bookings guarantees minimal disruption to other homes, enforcing `churn == 0` as a hard runtime invariant prevents cascading ripples, and hashing the canonical `(kind, helper, household, range)` tuple guarantees duplicate reports at the same reference time are safe no-ops.

## 2026-12-15 — Evaluation Harness, Golden & Synthetic Suites, and Checker Audit

### 18. Single-source-of-truth evaluation without pinning helper assignments (`evals/harness.py`, `evals/schema.py`)
- **Decision**: Use 30 golden scenarios written by me (`evals/scenarios/golden/G01.json..G30.json`) strictly from `DOMAIN_RULES.md` (zero overlap with Phase 3 probes or prompt examples) and a seeded 200-scenario synthetic generator (`evals/generate.py`) kept strictly separate from golden in every report. Never require an exact helper assignment; score validity, double-booking rate, continuity, fairness, and disruption churn directly through `homeops/constraints.py` and outbox factuality through `homeops/agent/outbox.py`.
- **Reason**: Many valid helper assignments exist for a given schedule. Evaluating through the exact same deterministic constraint functions used at runtime guarantees zero drift between runtime invariants and reported benchmark numbers.

### 19. Local-first incremental evaluation with `--resume`, `EVAL_MAX_MINUTES`, and human checker audit
- **Decision**: Run local Qwen3 8B evals sequentially with Ollama kept warm (`keep_alive`), append every scenario record immediately to `evals/results/<run_id>/raw.jsonl`, support `--resume <run_id>` and `EVAL_MAX_MINUTES` early stops, record machine/Ollama/prompt/git provenance in `config.json`, and provide `scripts/sample_for_review.py` + `scripts/checker_agreement.py` to audit automatic checker agreement against manual human labels.
- **Reason**: Multi-variant local benchmarks (`k=3` or `k=5`) take tens of minutes on laptop Apple Silicon hardware; crash-safe incremental logging and resumability prevent lost progress, while manual checker audits validate that automated scores reflect true quality.

## 2026-12-15 — FastAPI Service, Web/Mobile UIs, and Dual LIVE/DEMO Modes

### 20. `LIVE_MODE` vs scripted `DEMO_MODE` (`api/main.py`, `api/demo_client.py`)
- **Decision**: Support two runtime modes controlled by `DEMO_MODE`: `LIVE_MODE` (`DEMO_MODE=0`, default locally) calls Qwen3 8B via `OllamaClient`, while `DEMO_MODE=1` (for a public deployment) runs a scripted client with no model (`DemoReplayLLMClient`) and enables `POST /demo/reset`. Parsing answers come from a saved fixture; assignments and messages are built in code. Requests without a saved answer return a notice that the demo is scripted.
- **Reason**: Keeps the public portfolio demo at ₹0 hosting cost with zero model server or API keys, while preserving full live local Qwen3 8B execution locally and via Docker Compose (`host.docker.internal:11434`).

## 2026-12-15 — OR-Tools CP-SAT Solver & `llm_solver` Eval Variant

### 21. Solver vs agent (`homeops/solver/cpsat.py`, `evals/results/golden_k3/results.md`)
- **Decision**: Add `assign_with_solver(tasks, world, existing_bookings, time_limit_s=5)` built on OR-Tools CP-SAT as a deterministic scheduling backend paired with Qwen3 8B for language understanding and outbox drafting (`llm_solver`: `understand_request` → `expand_intent` → `assign_with_solver` → approval gate → outbox), and optionally use CP-SAT for disruption rescheduling with unaffected bookings frozen as constants (`use_solver=True` in `homeops/agent/disruption.py`). After every solve, `assign_with_solver()` unconditionally runs `homeops.constraints.validate_schedule()` and raises `SolverConstraintDisagreementError` on any violation rather than hiding discrepancies between the CP-SAT formulation and the single-source-of-truth validator.
- **Evidence** (from `evals/results/golden_k3/results.md` and `summary.json`, 30 golden scenarios × `k=3` on local `qwen3:8b` Q4_K_M, Apple M3 Pro):
  - **Same top accuracy & safety as `llm_validator`**: `llm_solver` matched `llm_validator` across every quality and safety metric — **96.7%** outcome accuracy, **100.0%** extraction F1, **100.0% / 100.0%** refusal precision/recall, **100.0%** valid schedule rate, **0.0%** double-booking (vs **6.7%** for `llm_agent` without validator), **0.00** disruption churn, **81.9%** continuity, **1.00** fairness, and **100.0%** message fact pass rate — with **0.00 validator rounds** and **0 solver/validator disagreements** across all 90 golden runs and 50 synthetic stress scenarios. Both share the exact same single miss (`G21`, in `understand_request`).
  - **Substantially lower tail latency and token usage**: replacing the LLM assignment call and validator repair loop (`0.69 ± 0.02` rounds in `llm_validator`, `0.73` in `llm_validator_native`) with CP-SAT (median solve time **3.96 ms**, max **41.97 ms** across 57 golden assign calls) cut **p95 latency by 49.0%** (`9,257 ± 184 ms` vs `18,134 ± 806 ms` for `llm_validator` prefetch, `24,608 ± 689 ms` for `llm_validator_native`, and `161,563 ± 13,393 ms` for `llm_validator_think`), cut **p50 latency by 16.8%** (`5,290 ± 84 ms` vs `6,356 ± 81 ms`), and cut **tokens per scenario by 36.8%** (`1,659 ± 0` vs `2,627 ± 16`, and **61.9%** fewer than `llm_validator_native`'s `4,358 ± 21`).
  - **Disruptions under contention**: on single-booking golden disruptions (`G23`–`G29`), Phase 5's ordered greedy strategy and CP-SAT achieve identical `0.00` churn and `81.9%` continuity. On multi-booking sick-day contention (`tests/test_solver.py::test_solver_disruption_comparison_beats_greedy_order_on_contention`), global CP-SAT rescheduling with frozen unaffected bookings preserved **100% continuity with 0 pending new-helper approvals and 0 churn**, whereas Phase 5's sequential greedy order locked in a shared returning helper early, dropping continuity to **66.7%** and triggering an unnecessary `NEW_HELPER_FOR_HOUSEHOLD` approval.
- **Reason & tradeoff**: Small local LLMs excel at natural-language boundaries (messy English/Hinglish intent extraction, ambiguity detection, and WhatsApp notifications), while combinatorial bin-packing with travel buffers and daily caps belongs in an exact solver. Keeping `llm_agent` (no validator), `llm_validator` (prefetch/native/think), and `llm_solver` side by side quantifies both the safety value of deterministic validation (+6.7 pp validity, eliminating 6.7% double-bookings) and the speed/token/optimality win of CP-SAT. The only structural cost of adding a solver is maintaining a second encoding of the rules in `cpsat.py`; running `constraints.validate_schedule()` unconditionally after every solve turns any model drift into a loud, immediate error rather than a silent bug.


## 2026-12-18 — Public Demo Hosting

### 22. Scripted demo on Render (API) and Vercel (web)
- **Decision**: `render.yaml` runs the API with `DEMO_MODE=1` on Render's free plan, using SQLite. Vercel builds `web/` with `VITE_API_BASE_URL` set to the Render URL. `CORS_ORIGINS` allows only the Vercel URL. Uvicorn trusts `X-Forwarded-For` so the rate limit counts each visitor and not Render's proxy.
- **Reason**: The scripted demo needs no model, secrets or paid plan. Losing the SQLite file on restart is fine because the world reseeds on start.
- **Trade-offs**: All visitors share one world, so two people pressing "Play demo" at once can see each other's changes. `X-Forwarded-For` can be faked, so the rate limit is a courtesy and not a security control. The free host sleeps when idle, so the page shows a "Waking the demo server" notice and retries, and "Play demo" stays disabled until the API answers.
