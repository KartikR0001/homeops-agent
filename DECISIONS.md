# Design decisions

What I chose and why. Measured numbers are in `evals/results/`.

## Models and data

**1. `Skill` and `TaskType` share the same six values.** The skill check becomes a subset test,
with no mapping table to maintain.

**2. `BTM Layout` is a known area with no helpers.** It gives the tests a request that has to be
refused because the area isn't served.

**3. Datetimes are stored in UTC and read back as `Asia/Kolkata`.** SQLite drops the offset.
Fixing that in the column type (`TZDateTime`) means no caller has to remember it.

**4. Task durations come from `data/task_catalog.yaml`.** The model never picks a length. The
values are rough estimates for a 1-2 BHK home: 60 minutes for a daily clean, 180 for a kitchen deep
clean, and cooking at 60 minutes for two people plus 10 for each extra person.

**5. The seed world is fixed.** `seed_world()` takes the week and a seed and never reads the
clock. It has two helpers named Priya to test ambiguous names, and two who serve both areas to
test the 45-minute travel buffer.

## Constraints and approvals

**6. Constraints and approval rules are plain Python.** An 8B model can read a request but is
unreliable at overlaps, midnight boundaries and daily caps. Pure functions can be tested at the
exact boundary. The model proposes, the code decides.

**7. The validator and the eval checker call the same functions.** Two copies would drift, and
the evals would then measure something the app doesn't enforce. The cost is that a bug in
`constraints.py` is invisible to the evals, which is why it has its own property tests.

**8. Boundary cases.**
- Working hours and daily caps are checked in IST, and a booking that crosses midnight is split.
- Two bookings in the same home need no travel buffer.
- The fairness ratio is `None` when one helper has no work and another does, because JSON has no
  infinity.

## Time and the baseline

**9. The model returns words, code works out dates.** `expand_intent()` turns "Tuesday morning"
into a dated window for one week, and rejects a window shorter than the task.

**10. The baseline is simple on purpose.** It handles clear English and refuses the rest as
`UNPARSEABLE`: Hinglish, vague timing, indirect phrasing. It never asks a question and never
backtracks. If a day is given without a time, it uses 08:00-21:00.

## Understanding requests

**11. JSON schema, glossary, six examples, one retry, thinking off.** This is level L4 of the
ladder in `evals/results/ladder.md`. The few-shot examples made the biggest difference. A schema
alone did not help. Thinking mode was much slower and scored lower on these probes. L6 (the q8
model) was skipped because the download stalled.

**12. Code cleans up the model's answer.** It drops a duration the text never mentioned, removes
duplicate tasks, and checks that each task type has a matching word in the request. If one has
none, it asks the model once more and then asks the user.

## Assignment and messages

**13. The candidate search sees only committed bookings.** It does not know about other tasks in
the same plan, so the model can still double-book a helper. That keeps the tool stateless, and it
means running without the validator measures something real.

**14. `prefetch` is the default over native tool calls.** Sending the top five candidates per
task in one call uses fewer tokens and turns. Native mode is capped at 8 calls, which a busy
request can use up.

**15. Messages are fact-checked, with a template as fallback.** Names, days and times must match
the bookings. A dull message is better than one with the wrong time.

## Disruptions

**16. One model call to read the report, code for the rest.** Names are matched against the
roster, and "Priya" returns a question because there are two. Time ranges are computed in
`time_rules.py`.

**17. Everything unaffected is frozen.** For each affected booking the order is: a familiar helper
at the same time, any valid helper at the same time, another time in the window, then drop it and
ask for approval. The code asserts that no other booking changed. Reports are hashed on kind,
helper, household and time range, so sending one twice has no effect.

## Evals

**18. Scenarios never expect a particular helper.** Several assignments can be correct, so the
harness scores validity, continuity, fairness and churn. The 30 golden scenarios, written by me
from `DOMAIN_RULES.md`, are reported separately from the synthetic ones.

**19. Runs are saved as they go.** A full local run takes hours, so each record is appended to
`raw.jsonl` and `--resume` continues from there. Ten outputs were also checked by hand to see how
far the checker can be trusted.

## API and demo

**20. `DEMO_MODE=1` is scripted.** It uses saved parsing answers, and code builds the assignments
and messages. That allows a free public demo without a model server. Any other request gets a
notice saying the demo is scripted. The live mode uses Qwen3 8B through Ollama.

## Solver

**21. CP-SAT for assignment, as a separate variant.** On the golden set at k=3, `llm_solver` had
the same accuracy and valid rate as `llm_validator`, with about half the p95 latency and about a
third fewer tokens (`evals/results/golden_k3/results.md`). Both miss G21, which goes wrong before
assignment.

It also does better when several bookings compete for the same helpers. In
`test_solver_disruption_comparison_beats_greedy_order_on_contention`, the greedy order uses up a
shared familiar helper too early and the solver does not.

The cost is a second encoding of the rules in `cpsat.py`. Every solution goes through
`validate_schedule()`, and a disagreement raises an error.

## Hosting (2026-12-18)

**22. The scripted demo runs on Render (API) and Vercel (web).** It needs no model, secrets or
paid plan, and losing the SQLite file on restart is fine because the world reseeds.

Trade-offs:
- All visitors share one world, so two people pressing "Play demo" together can see each other's
  changes.
- `X-Forwarded-For` can be faked, so the rate limit is a courtesy and not a security control.
- The free host sleeps when idle. The page shows a waking-up notice and keeps "Play demo" disabled
  until the API answers.
