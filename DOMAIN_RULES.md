# Domain rules

The rules the constraint engine, approval policy, planner and golden scenarios follow.
Change them only together with an entry in [DECISIONS.md](DECISIONS.md).

## Fixed rules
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

## Approval gate (decided in code, never by the LLM)
A change needs human approval if ANY of these is true:
- a helper moves to a different household than originally planned;
- a booking's start time shifts by more than 2 hours;
- a household gets a helper it has never had before;
- a task is dropped without a replacement.

## Notifications
Messages go into an `outbox` table only (no real SMS/WhatsApp). They are short,
WhatsApp-style, and in Hinglish when the request was in Hinglish.
