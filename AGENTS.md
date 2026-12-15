# HomeOps Agent: project context

## What this is
An AI dispatcher for household help in Bengaluru. A household writes a request in
English or Hinglish ("Deep clean the kitchen Saturday morning, laundry Tuesdays and
Fridays, cook dinner for 4 on weekdays"). The system turns it into structured tasks,
assigns trained helpers, handles same-day disruptions ("Priya called in sick") with the
fewest possible changes, and asks a human to approve risky changes.

It is a portfolio project. Its value is in being correct, measured and honest, not in
having many features. It runs entirely on a free local model.

## Core design rule: the LLM proposes, code decides
- The LLM understands requests and proposes plans.
- Deterministic Python code in `homeops/constraints.py` decides whether a plan is valid.
- The SAME constraint functions are used by (a) the validator in the agent loop and
  (b) the eval checker. There is one source of truth. Never duplicate constraint logic.

## Model and runtime (small-model rules)
- LLM: Qwen3 8B running locally through Ollama (OpenAI-compatible API,
  default http://localhost:11434). Model tag, quantization, context size, sampling
  settings, thinking on/off and timeouts live in config/llm.yaml, never in code.
- Always set num_ctx explicitly (default 8192). Ollama's default context is small and
  silently truncates prompts. Warn loudly if a prompt might not fit.
- Every LLM call returns STRUCTURED output constrained by a JSON schema (Ollama's
  `format` parameter) and validated with Pydantic. Never parse free text from the model.
- One decision per call. Short prompts (aim under ~800 tokens of instructions), flat
  schemas with enums, short ids (T1, H3) in prompts mapped back in code.
- Code drives the loop; the model never runs an open-ended multi-step plan.
- Deterministic pre- and post-processing in code: Hinglish glossary, name matching,
  date expansion, de-duplication. The model never computes dates or resolves names.
- On invalid output: send the exact validation error back once, then give up safely
  (REFUSE with MODEL_OUTPUT_INVALID). Never guess.
- Thinking mode is a measured config choice, not an assumption. Use Qwen3's recommended
  sampling settings for each mode; no greedy decoding with thinking on.
- Record latency, token counts, retries and first-try validity for every call. Cost is
  ₹0, so speed and reliability are the numbers that matter.

## Fixed domain rules (do not change without updating DECISIONS.md)
- Time zone: Asia/Kolkata. All datetimes are timezone-aware.
- Planning horizon: one week (Monday 00:00 to Sunday 23:59). Recurring tasks are
  expanded into dated tasks for that week only.
- Time words: morning = 08:00-12:00, afternoon = 12:00-16:00, evening = 17:00-21:00,
  "weekdays" = Mon-Fri, "weekend" = Sat-Sun.
- Areas: HSR Layout, Koramangala (optionally one more, e.g. BTM Layout).
- Travel buffer between bookings in different homes: 30 min (same area) / 45 min
  (different areas).
- Each helper has: skills, home area(s) they serve, working hours, a daily hours cap.
- Hard constraints: no overlapping bookings per helper; skills match; helper serves the
  area; booking inside the task's time window; inside the helper's working hours;
  daily cap respected; travel buffer respected.
- Soft goals: continuity (prefer a helper the household has had before) and fairness
  (spread work evenly across helpers).

## Three outcomes for every request
- ASSIGN: the request is clear and feasible.
- REFUSE: impossible (no helper has the skill, the window is too short, the area isn't
  served). Always give the specific reason.
- CLARIFY: ambiguous ("cook dinner sometime"). Ask ONE specific question. Never guess.

## Approval gate (rules, not LLM judgment)
A change needs human approval if ANY of these is true:
- a helper moves to a different household than originally planned;
- a booking's start time shifts by more than 2 hours;
- a household gets a helper it has never had before;
- a task is dropped without a replacement.

## Notifications
Messages go into an `outbox` table only (no real SMS/WhatsApp). They are short,
WhatsApp-style, and in Hinglish when the request was in Hinglish.

## Stack
Python 3.11+, Pydantic v2, SQLAlchemy 2, SQLite for dev and evals, PostgreSQL via Docker
Compose for the demo, FastAPI, pytest, Ollama + Qwen3 8B. LLM access only through
`homeops/llm/client.py` (OllamaClient by default; an OpenAI-compatible client exists only
for an optional comparison run). Front end: React + TypeScript (Vite). Optional mobile:
Expo (React Native).

## Engineering rules
- Every tool and LLM input/output is a Pydantic model.
- Unit tests never call a real LLM. Use `FakeLLMClient` with recorded responses. Tests
  must pass with Ollama stopped.
- No secrets in the repo. Use `.env` (gitignored) and `.env.example`.
- Every number shown in README.md comes from a file written by the eval harness
  (`evals/results/`). Never type numbers by hand. Never invent results.
- No company names, logos or branding of real companies in the app UI.
- Small, focused commits. Update BUILD_LOG.md at the end of each phase with the date,
  what was built, and what was hard.
- Record every design decision with its reason in DECISIONS.md.
- If something in a prompt conflicts with this file, stop and ask instead of guessing.

## Out of scope
Voice input, real payments, real messaging, user accounts beyond a simple role switch
(household / ops), multi-week planning, paid LLM APIs (except one optional comparison
run at the very end, only if I ask for it).
