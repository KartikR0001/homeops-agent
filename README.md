# HomeOps Agent

An AI dispatcher for household help that runs free on a laptop with Qwen3 8B.

![HomeOps demo](docs/demo.gif)

You write a request in English or Hinglish. HomeOps turns it into tasks, assigns helpers, and handles same-day changes like "Priya called in sick" with the fewest possible changes. The model proposes. Plain Python code decides whether a plan is valid. Headline result: on 30 scenarios written by me, `llm_solver` reaches 96.7% outcome accuracy, 0.0% double-booking and 9422 ms p95 latency, all on a laptop at ₹0 API cost. That variant uses the model to read requests and a solver to assign helpers. The app itself runs `llm_validator`, where the model also assigns helpers: the same 96.7% accuracy, but 18613 ms p95. Details are in [Results](#results).

The GIF shows the scripted demo, with no model running. [Run it locally](#run-it-locally) to use Qwen3 8B.

Demo video: link coming soon.

## The problem

This is my understanding of the problem, not a claim about how any company works. Household help schedules (cooking, cleaning, laundry, dishes) break on same-day changes: a helper is sick, a visit is added or cancelled. Fixing this by hand across several homes can double-book a helper, break travel time between neighbourhoods, go over daily hours, or send a helper a home has never met without anyone checking.

Dispatch needs two different skills. Reading messy English and Hinglish needs a language model. Enforcing hard rules needs code that can be tested. HomeOps keeps those two apart.

## Architecture

```mermaid
flowchart LR
    Req["Household request<br/>(English / Hinglish)"] --> Gloss["Glossary and pre-process<br/>(code)"]
    Gloss --> Und["Understand<br/>(Qwen3 8B, JSON schema)"]
    Und -->|CLARIFY or REFUSE| Out["Question or refusal"]
    Und -->|tasks| Exp["Expand dates and windows<br/>(code, IST)"]
    Exp --> Assign["Assign helpers<br/>(LLM, or CP-SAT solver)"]
    Assign --> Val["Validate<br/>(code: constraints.py)"]
    Val -->|violations, LLM mode| Assign
    Val -->|valid| Gate["Approval gate<br/>(rules: policy.py)"]
    Gate --> Outbox["Outbox<br/>(LLM draft, fact check, template fallback)"]

    Dis["Disruption report<br/>(Priya called in sick)"] --> DisParse["Parse disruption<br/>(Qwen3 8B, JSON schema)"]
    DisParse --> Resolve["Resolve names and time range<br/>(code)"]
    Resolve -->|ambiguous name| Out
    Resolve --> Freeze["Freeze unaffected bookings"]
    Freeze --> Resched["Reschedule affected ones<br/>(greedy or CP-SAT)"]
    Resched --> Val
```

In the `llm_solver` variant, the assign step uses OR-Tools CP-SAT instead of an LLM call. Its output still goes through `homeops/constraints.py:validate_schedule()`. The runtime validator and the eval checker call the same functions.

## Results

<!-- RESULTS:START -->
# HomeOps Eval Results (`golden`, run `golden_k5`)

- Model: `qwen3:8b` (Q4_K_M), `num_ctx=8192`, API cost: ₹0
- Machine: Apple M3 Pro, 18 GB RAM, Ollama `0.40.22`
- Runs: `k=5` (`rules_only` `k=1`), seed `42`, git `uninitialized`
- Checker audit agreement: **90.0%** (9/10 human-labeled outputs, Cohen's κ=0.80)

## Core Quality & Safety

| Variant | k | Outcome Acc | Extract F1 (P / R) | Refusal P / R | Clarify Acc | Valid Rate | Double-Book | Churn | Continuity | Fairness (max/min) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **rules_only** | 1 | 50.0% | 71.4% (71.4% / 71.4%) | 35.0% / 77.8% | 0.0% | 96.7% | 0.0% | 0.00 | 83.1% | 1.00 |
| **llm_agent** | 5 | 93.3% | 100.0% (100.0% / 100.0%) | 100.0% / 88.9% | 75.0% | 93.3% | 6.7% | 0.00 | 81.8% ± 0.1% | 1.00 |
| **llm_validator** | 5 | 96.7% | 100.0% (100.0% / 100.0%) | 100.0% / 100.0% | 75.0% | 100.0% | 0.0% | 0.00 | 81.9% | 1.00 |
| **llm_validator_native** | 5 | 93.3% | 92.9% (92.9% / 92.9%) | 90.0% / 100.0% | 75.0% | 100.0% | 0.0% | 0.00 | 80.6% ± 0.4% | 1.00 |
| **llm_validator_think** | 5 | 88.0% ± 4.5% | 74.3% ± 9.7% (74.3% ± 9.7% / 74.3% ± 9.7%) | 72.3% ± 8.0% / 100.0% | 100.0% | 100.0% | 0.0% | 0.00 | 82.1% ± 0.2% | 1.00 |
| **llm_solver** | 5 | 96.7% | 100.0% (100.0% / 100.0%) | 100.0% / 100.0% | 75.0% | 100.0% | 0.0% | 0.00 | 81.9% | 1.00 |

## Approvals, Outbox, Reliability & Speed

| Variant | Approval R / P | Msg Fact Pass | Template Fallback | Valid 1st Try | Repair Rate | Val Rounds | p50 ms | p95 ms | Tokens / Scen |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **rules_only** | 50.0% / 50.0% | 100.0% | 0.0% | 100.0% | 0.0% | 0.00 | 6 | 15 | 0 |
| **llm_agent** | 100.0% / 50.0% | 100.0% | 6.7% ± 4.9% | 100.0% | 0.0% | 0.57 | 6557 ± 416 | 18486 ± 3878 | 2469 ± 9 |
| **llm_validator** | 100.0% / 50.0% | 100.0% | 8.6% ± 3.6% | 100.0% | 0.0% | 0.69 ± 0.01 | 6676 ± 207 | 18613 ± 726 | 2626 ± 17 |
| **llm_validator_native** | 100.0% / 37.3% ± 3.3% | 100.0% | 10.5% ± 4.7% | 100.0% | 0.0% | 0.73 | 8301 ± 597 | 23450 ± 1489 | 4362 ± 16 |
| **llm_validator_think** | 100.0% / 66.7% ± 18.3% | 100.0% | 8.5% ± 4.6% | 100.0% | 0.0% | 0.42 ± 0.08 | 29396 ± 5066 | 161578 ± 15024 | 2811 ± 369 |
| **llm_solver** | 100.0% / 50.0% | 100.0% | 11.4% ± 2.3% | 100.0% | 0.0% | 0.00 | 5135 ± 70 | 9422 ± 847 | 1664 ± 8 |
<!-- RESULTS:END -->

- **Run**: `golden_k5`, k=5 for the model variants (`rules_only` k=1), seed 42, model `qwen3:8b` (`Q4_K_M`, `num_ctx=8192`), Ollama `0.40.22`, Apple M3 Pro with 18 GB RAM, API cost ₹0.
- **Prompt versions**: `understand_v1.md@114f9461`, `assign_v1.md@6b6cfbaa`, `outbox_v1.md@40790bde`, `disruption_v1.md@7a6e7b35`, `disruption_outbox_v1.md@fba777b8`.
- **Checker agreement**: 90.0% (9 of 10 outputs, Cohen's κ 0.80), from my own manual review of 10 outputs (`scripts/sample_for_review.py`, `scripts/checker_agreement.py`). The sample was split on purpose: five outputs the checker passed and five it failed, picked at random within each group. The review was not blind, because the review file shows the checker's verdict. The one disagreement was G26: the checker passed a household cancellation because the outcome and the facts were right, but the message said "No replacement helper available", which reads like a service failure, and it did not name the day. The message check covers names, days and times, not whether the message fits the disruption type. With n=10, this is a rough estimate, and two of the ten were the same scenario (G21).
- **Small samples**: the golden set has 30 scenarios, written by me. Clarify accuracy is measured on 4 scenarios, disruption churn on 6, approval recall and precision on 2, and refusal on 9. Treat those columns as rough. One scenario moves outcome accuracy by 3.3 points.
- **Provenance**: the run was made before git was set up, so it records `git uninitialized`. The repository's first commit came after the run.

**Key findings** (numbers from `evals/results/golden_k5/summary.json`):

1. **Validation removed double-bookings in this test set.** With the validator off (`llm_agent`), valid schedules were 93.3% and double-booking was 6.7%. With it on (`llm_validator`), valid schedules were 100.0% and double-booking 0.0%. The 6.7% is two scenarios, G08 and G15. This is a small test, not a proof.
2. **CP-SAT matched the LLM assigner at lower cost.** `llm_solver` had the same 96.7% outcome accuracy and 100.0% valid rate as `llm_validator`. Its p95 latency was 9422 ms against 18613 ms (49.4% lower), and tokens per scenario were 1664 against 2626 (36.6% lower).
3. **Prefetch did better than native tool calling.** `llm_validator` scored 96.7% outcome accuracy and 100.0% extraction F1 at 2626 tokens per scenario. `llm_validator_native` scored 93.3% and 92.9% at 4362 tokens (1.66× more). The gap comes mostly from one scenario, G08 (see below), so it is weak evidence.
4. **Thinking mode was too slow to use, and I can't say whether it is more or less accurate.** `llm_validator_think` had a p95 latency of 161578 ms (8.7× the validator), and 19 of its 150 records hit the 120-second client timeout. Those timeouts are 19 of its 21 failures, and they are the main reason it scored 88.0% ± 4.5% outcome accuracy and 74.3% ± 9.7% extraction F1. On the 131 records that did not time out, it got 129 outcomes right (98.5%), against 126 (96.2%) for `llm_validator` on the same scenarios and runs. The timed-out cases may be the harder ones, so this is not a fair win for thinking either. It did raise clarify accuracy from 75.0% to 100.0%, on 4 scenarios.

## Making a small model reliable

<!-- LADDER:START -->
# Tool-Calling Quality Ladder (`qwen3:8b`)

- Probes: 25 (`evals/probes/understand.jsonl`)
- Runs per level: 3 (values shown as mean and min–max spread)

| Level | Config | Model | Valid 1st Try | Correct Action | Intent F1 | Invented Rate | p50 ms | p95 ms |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **L0** | Native tool calling, plain prompt | `qwen3:8b` | 92.0% (88–96%) | 68.0% (64–72%) | 27.8% (25–33%) | 0.0% (0–0%) | 1815 (1798–1825) | 4813 (4051–5612) |
| **L1** | + JSON-schema constrained structured call | `qwen3:8b` | 84.0% (80–88%) | 62.7% (60–64%) | 19.4% (14–22%) | 0.0% (0–0%) | 1569 (1504–1688) | 3998 (3855–4261) |
| **L2** | + Hinglish glossary pre-processing | `qwen3:8b` | 74.7% (72–80%) | 69.3% (64–72%) | 35.6% (26–46%) | 2.7% (0–4%) | 2155 (2095–2246) | 4298 (4149–4404) |
| **L3** | + Few-shot examples (understand_v1.md) | `qwen3:8b` | 100.0% (100–100%) | 100.0% (100–100%) | 100.0% (100–100%) | 0.0% (0–0%) | 2025 (1960–2059) | 3443 (3327–3503) |
| **L4** | + Repair retry and invention check | `qwen3:8b` | 100.0% (100–100%) | 100.0% (100–100%) | 100.0% (100–100%) | 0.0% (0–0%) | 1992 (1972–2020) | 3460 (3321–3624) |
| **L5** | + Thinking mode on | `qwen3:8b` | 100.0% (100–100%) | 93.3% (92–96%) | 88.9% (83–92%) | 0.0% (0–0%) | 13485 (12392–14154) | 81025 (76040–87590) |

- Skipped `L6`: model `qwen3:8b-q8_0` not present in local Ollama
<!-- LADDER:END -->

These numbers come from 25 probes run 3 times each, on the same probes used to tune the prompt, so L3 and L4 at 100.0% are a development-set result, not a held-out one. The glossary (L2) lifted Intent F1 from 19.4% to 35.6%, but it also lowered valid-first-try and raised the invented-detail rate. Few-shot examples in `prompts/understand_v1.md` (L3) were the biggest step: Intent F1 went to 100.0% at 2025 ms p50. The repair retry (L4) held that at 1992 ms p50 and 3460 ms p95. Thinking mode (L5) cost 13485 ms p50 (6.8× slower) and 81025 ms p95 (23.4× slower) and dropped Intent F1 to 88.9%. No ladder probe timed out, so that drop is the model's own, on a small set. L1 scored below L0 on correct action, so structured output alone did not help.

## A sick-day walkthrough

This table comes from the scripted demo: `DEMO_MODE=1 PYTHONPATH=. .venv/bin/python scripts/demo_sick_day.py`. No model runs. The parsed request and sick-day report come from saved example answers, and code fills in the helper assignments and the outbox message, so the output is the same every time. The rescheduling, validation and approval steps are the real code. Seed 42: HH1 sends the main request, then "Priya S called in sick today" arrives at `2026-12-14T07:00:00+05:30`. Without `DEMO_MODE=1` the script calls the live local model instead, and its output can differ.

| Mark | Booking | HH | Task | Before | After |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **CHANGED** | `B_SEED_1` | `HH1` | `cleaning` | Priya S (H1) \| Mon 08:30-09:30 [planned] | Sunita Verma (H9) \| Mon 08:30-09:30 [planned] |
| frozen | `B_SEED_2` | `HH1` | `cooking` | Lakshmi Devi (H3) \| Mon 18:00-19:20 [planned] | Lakshmi Devi (H3) \| Mon 18:00-19:20 [planned] |
| frozen | `B__initial_4` | `HH1` | `cooking` | Lakshmi Devi (H3) \| Mon 19:30-20:50 [planned] | Lakshmi Devi (H3) \| Mon 19:30-20:50 [planned] |
| frozen | `B__initial_2` | `HH1` | `laundry` | Savita Gowda (H7) \| Tue 08:00-09:00 [pending_approval] | Savita Gowda (H7) \| Tue 08:00-09:00 [pending_approval] |
| frozen | `B_SEED_3` | `HH2` | `laundry` | Anitha Rao (H4) \| Tue 09:00-10:00 [planned] | Anitha Rao (H4) \| Tue 09:00-10:00 [planned] |
| frozen | `B__initial_5` | `HH1` | `cooking` | Lakshmi Devi (H3) \| Tue 17:00-18:20 [planned] | Lakshmi Devi (H3) \| Tue 17:00-18:20 [planned] |
| frozen | `B__initial_6` | `HH1` | `cooking` | Lakshmi Devi (H3) \| Wed 17:00-18:20 [planned] | Lakshmi Devi (H3) \| Wed 17:00-18:20 [planned] |
| frozen | `B_SEED_4` | `HH5` | `cooking` | Priya K (H2) \| Wed 18:30-19:40 [planned] | Priya K (H2) \| Wed 18:30-19:40 [planned] |
| frozen | `B_SEED_5` | `HH6` | `deep_cleaning` | Kavitha Nair (H5) \| Thu 09:00-11:00 [planned] | Kavitha Nair (H5) \| Thu 09:00-11:00 [planned] |
| frozen | `B__initial_7` | `HH1` | `cooking` | Lakshmi Devi (H3) \| Thu 17:00-18:20 [planned] | Lakshmi Devi (H3) \| Thu 17:00-18:20 [planned] |
| frozen | `B__initial_3` | `HH1` | `laundry` | Savita Gowda (H7) \| Fri 08:00-09:00 [pending_approval] | Savita Gowda (H7) \| Fri 08:00-09:00 [pending_approval] |
| frozen | `B_SEED_6` | `HH7` | `cooking` | Rekha Patil (H8) \| Fri 12:30-13:30 [planned] | Rekha Patil (H8) \| Fri 12:30-13:30 [planned] |
| frozen | `B__initial_8` | `HH1` | `cooking` | Lakshmi Devi (H3) \| Fri 17:00-18:20 [planned] | Lakshmi Devi (H3) \| Fri 17:00-18:20 [planned] |
| frozen | `B__initial_1` | `HH1` | `deep_cleaning` | Priya S (H1) \| Sat 08:00-11:00 [planned] | Priya S (H1) \| Sat 08:00-11:00 [planned] |

- **Invariants**: schedule violations 0, churn 0. Every unaffected booking stayed as it was.
- **Approvals**: none for the replacement. Sunita Verma has served HH1 before and keeps the same slot.
- **Outbox (`HH1 / en`, written by the demo script, not the model)**: "Priya S is unavailable. Sunita Verma will cover cleaning on Mon 08:30-09:30 (who has served your home before)."
- **Replay**: sending the same report at the same timestamp again created no new approvals and no new messages.

## Design decisions and trade-offs

The full reasons are in [DECISIONS.md](DECISIONS.md).

- **The LLM proposes, code decides.** `homeops/constraints.py` is the single source of truth for the runtime validator, the eval checker and the solver's post-check. Code does the checking so a small model's arithmetic mistakes cannot reach a household.
- **Dates and names live in code.** `homeops/time_rules.py` does the `Asia/Kolkata` calendar maths. Name matching in code returns CLARIFY when "Priya" matches both `Priya S` and `Priya K`.
- **Approvals are rules.** `homeops/policy.py` flags a helper moving homes, a start shift over 2 hours, a new helper for a household, and a dropped task. The model is not asked whether a change is risky.
- **A local 8B model.** Qwen3 8B costs ₹0 and runs offline. It forces short prompts, JSON-schema output and code guardrails. The cost is speed and a lower ceiling on hard cases.
- **Prefetch versus native tools.** Prefetch sends a compact table of candidates in one call. Native tool calling uses several turns and more tokens (finding 3).
- **Thinking on or off.** I measured both on the ladder and the golden set. Thinking was much slower and often hit the timeout (finding 4), so `config/llm.yaml` keeps it off for the main steps.

## Where it still fails

These are real entries from [evals/results/golden_k5/failures.md](evals/results/golden_k5/failures.md). The "why" lines are my reading of the traces, not tested causes.

1. **G21: guessing a day instead of asking.** Request: "Can someone cook lunch for 3 people in the afternoon?" It has no day. In all 5 runs, `llm_validator`, `llm_solver`, `llm_agent` and `llm_validator_native` returned ASSIGN with 5 weekday lunches instead of CLARIFY. *Why*: with thinking off, the model read it as a weekday routine (the trace shows one extracted intent, expanded to 5 tasks). Thinking mode answered CLARIFY on G21. *Fix to try*: a negative few-shot example, and a code check that returns CLARIFY when days appear without any day word in the text. Not tried.
2. **G15: double-booking one helper.** Request: clean the kitchen and wash dishes, both Wednesday 10:00-11:00, with one helper. `llm_agent` (validator off) assigned both to the same helper in all 5 runs. *Why*: the candidate tool only checks bookings already committed, not tasks in the same plan. *Fix*: keep the validator on or use the solver, which refused G15 cleanly in every run. A related failure: `llm_agent` also overlapped two tasks on G08 in all 5 runs.
3. **G08: the native tool loop repeats the same slot.** Request: "budhvar subah jhadu-pocha aur bartan karwa do". `llm_validator_native` extracted both tasks, then proposed the same helper and slot for both in each of its validator rounds, and ended in REFUSE, in all 5 runs. *Why (hypothesis)*: the long tool history may have confused the model. The assign prompt was close to the 8192-token context limit, so truncation is also possible. I have not tested either. *Fix*: use prefetch or the solver, which passed G08.

## What I'd do differently

- Start with CP-SAT for assignment and keep the LLM at the language edges only (understanding and outbox).
- Raise the HTTP timeout for the thinking variant, or leave it out of default runs. It took most of the run time.
- Build a held-out set of probes, and review far more than 10 outputs in the checker audit before freezing any table.
- Initialise git on day one, so a run records a real commit.

## How I built this

I built it over two days (the dated entries in [BUILD_LOG.md](BUILD_LOG.md) are 2026-12-14 and 2026-12-15). Each entry in the log describes a phase: domain models and seed world, constraint engine, time rules and baseline, the local LLM layer, the assignment agent, disruptions, the eval harness, the API with the web and mobile apps, and the CP-SAT solver.

- **Tools and models**: per my own notes, I used Gemini 4 Neon, Hydrogen and Carbon in Antigravity to build the phases, and Claude Code for final verification and this documentation pass. BUILD_LOG.md does not record which tool or model did which phase, and there is no git history to check it against, so I make no per-phase claim.
- **Test scenarios**: I wrote the 30 golden scenarios myself. The AI tools built the code around them.
- **Gates**: the log says each phase was checked with `ruff`, `mypy` and offline `pytest` using `FakeLLMClient`, and the constraint engine also has `hypothesis` property tests. CI runs lint, mypy, pytest and the number tracer.
- **Caught or fixed along the way (from BUILD_LOG.md)**: SQLite dropping time zones (fixed with a `TZDateTime` type), a small-model habit of inventing a `duration_override` (stripped in code), twelve-hour and twenty-four-hour times in outbox fact checks, two golden scenarios whose approval expectations had to match the seed history, and SQLite threading in the Playwright run.
- **Not done**: the mobile app (Expo) is built per the log, but I have not shown it running. The 200-scenario synthetic suite has not been run, and the checker audit covers only 10 outputs.

## Run it locally

1. Install and check (Python 3.12 via `uv`; the Makefile sets 3.12):
   ```bash
   make install
   make lint typecheck test
   ```
   The unit tests use `FakeLLMClient` and pass with Ollama stopped. The tracer counts them as 77.
2. Install Ollama and pull the model:
   ```bash
   brew install ollama
   ollama serve &
   ollama pull qwen3:8b
   ```
3. Start the API and leave it running. `DEMO_MODE=1` is the scripted demo, which needs no model:
   ```bash
   DEMO_MODE=1 .venv/bin/uvicorn api.main:app --port 8000
   ```
4. In a second terminal, start the web console (needs Node.js):
   ```bash
   cd web && npm install && npm run dev
   ```
5. Open http://localhost:5173 and click **Play demo**. Only a few example requests work in the scripted demo.
6. To type your own requests, stop the API and start it without `DEMO_MODE=1`, with Ollama running. The first request is slow while the model loads.

## Reproduce the evals

```bash
make trace-numbers   # check this README against the committed run
make eval-golden     # run the golden suite again, into a new folder
make results-table   # rebuild the results table from the newest finished run
```

`make eval-golden` writes to a new timestamped folder and leaves the published `golden_k5` run alone. It runs k=5 and took about 4 hours 18 minutes of wall-clock time on the M3 Pro (`2026-12-15`, 17:40 to 21:58). Most of that was the thinking variant. Re-runs will give slightly different numbers because the model is not deterministic. `make eval-all` also runs the 200-scenario synthetic suite, which I have not run. `make trace-numbers` fails if any number in this README or `docs/` has no source in `evals/results/`. After a new run it compares against that run, so expect failures until the text is updated. To check against the published run, use `.venv/bin/python scripts/trace_numbers.py --run-id golden_k5`.

## Limitations

- One planning week, Monday to Sunday, `Asia/Kolkata`. No multi-week planning.
- The outbox is a database table. No real WhatsApp or SMS, no payments, no voice.
- Thirty golden scenarios is a small test. Several columns rest on 2 to 9 scenarios.
- The checker's agreement with a human reviewer was measured on only 10 outputs.
- `DEMO_MODE=1` is scripted: saved parsing answers, with assignments and messages filled in by code. Only a few example requests work. Free-text input needs local Ollama.
- The demo GIF shows the scripted demo, not a live model.
- `docker compose` path not tested. The compose file and Dockerfiles are in the repo, but use the local steps above.
- More open problems are listed in [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md).

## License

MIT. See [LICENSE](LICENSE).
