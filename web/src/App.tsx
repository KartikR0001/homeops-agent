import { useCallback, useEffect, useState } from "react";
import {
  api,
  IS_HOSTED_API,
  type ApprovalRequest,
  type DisruptionAgentResponse,
  type HealthResponse,
  type OutboxMessage,
  type RequestAgentResponse,
  type ScheduleBookingItem,
  type ScheduleResponse,
} from "./api";

// A free host sleeps when idle and needs about a minute to wake.
const WAKE_NOTICE_MS = 2_500;
const WAKE_RETRY_MS = 4_000;
const WAKE_LIMIT_MS = 120_000;

const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

const HOUSEHOLD_COLORS: Record<string, string> = {
  HH1: "#dbeafe",
  HH2: "#dcfce7",
  HH3: "#fef3c7",
  HH4: "#fce7f3",
  HH5: "#e0e7ff",
  HH6: "#ccfbf1",
  HH7: "#ffedd5",
  HH8: "#f3e8ff",
};

const REASON_PLAIN_WORDS: Record<string, string> = {
  NEW_HELPER_FOR_HOUSEHOLD: "First time this helper is assigned to this household",
  TIME_SHIFT_OVER_2H: "Booking start time shifted by more than 2 hours",
  HELPER_MOVED_HOUSEHOLD: "Helper moved to a different household than planned",
  TASK_DROPPED: "Task dropped without a replacement",
};

function istDayIndex(iso: string): number {
  // Parse YYYY-MM-DD directly from ISO string in IST (+05:30)
  const d = new Date(iso);
  const istMs = d.getTime() + 5.5 * 3600 * 1000;
  const istDate = new Date(istMs);
  // getUTCDay(): 0=Sun..6=Sat -> map to 0=Mon..6=Sun
  const day = istDate.getUTCDay();
  return day === 0 ? 6 : day - 1;
}

function fmtTimeRange(startIso: string, endIso: string): string {
  const fmt = (iso: string) => {
    const d = new Date(new Date(iso).getTime() + 5.5 * 3600 * 1000);
    const hh = String(d.getUTCHours()).padStart(2, "0");
    const mm = String(d.getUTCMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
  };
  return `${fmt(startIso)}-${fmt(endIso)}`;
}

export function App() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [schedule, setSchedule] = useState<ScheduleResponse | null>(null);
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([]);
  const [outbox, setOutbox] = useState<OutboxMessage[]>([]);

  const [selectedHh, setSelectedHh] = useState("HH1");
  const [requestText, setRequestText] = useState(
    "Deep clean the kitchen Saturday morning, laundry Tuesdays and Fridays, cook dinner for 4 on weekdays",
  );
  const [requestResult, setRequestResult] = useState<RequestAgentResponse | null>(null);

  const [disruptionText, setDisruptionText] = useState("Priya S called in sick today");
  const [disruptionResult, setDisruptionResult] = useState<DisruptionAgentResponse | null>(null);
  const [changedBookingIds, setChangedBookingIds] = useState<Set<string>>(new Set());
  const [lastChurn, setLastChurn] = useState<number | null>(null);

  const [thinking, setThinking] = useState(false);
  const [demoLog, setDemoLog] = useState<string[]>([]);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [waking, setWaking] = useState(false);

  const refreshAll = useCallback(async () => {
    const [h, sc, ap, ob] = await Promise.all([
      api.health(),
      api.schedule("2026-12-14"),
      api.approvals(),
      api.outbox(),
    ]);
    setHealth(h);
    setSchedule(sc);
    setApprovals(ap.approvals);
    setOutbox(ob.messages);
  }, []);

  useEffect(() => {
    let cancelled = false;
    let retryTimer: number | undefined;
    const startedAt = Date.now();
    const noticeTimer = window.setTimeout(() => {
      if (!cancelled && IS_HOSTED_API) setWaking(true);
    }, WAKE_NOTICE_MS);

    async function load() {
      try {
        await refreshAll();
      } catch (err: unknown) {
        if (cancelled) return;
        if (IS_HOSTED_API && Date.now() - startedAt < WAKE_LIMIT_MS) {
          retryTimer = window.setTimeout(load, WAKE_RETRY_MS);
          return;
        }
        setErrorMsg(err instanceof Error ? err.message : String(err));
      }
      window.clearTimeout(noticeTimer);
      if (!cancelled) setWaking(false);
    }
    void load();

    return () => {
      cancelled = true;
      window.clearTimeout(noticeTimer);
      window.clearTimeout(retryTimer);
    };
  }, [refreshAll]);

  async function handleSubmitRequest(e: React.FormEvent) {
    e.preventDefault();
    if (!requestText.trim()) return;
    setErrorMsg(null);
    setThinking(true);
    try {
      const res = await api.submitRequest(selectedHh, requestText);
      setRequestResult(res);
      await refreshAll();
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setThinking(false);
    }
  }

  async function handleSubmitDisruption(e: React.FormEvent) {
    e.preventDefault();
    if (!disruptionText.trim()) return;
    setErrorMsg(null);
    setThinking(true);
    try {
      const res = await api.submitDisruption(disruptionText);
      setDisruptionResult(res);
      if (res.outcome === "ASSIGN") {
        setChangedBookingIds(new Set(res.changed_booking_ids));
        setLastChurn(res.churn);
      }
      await refreshAll();
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setThinking(false);
    }
  }

  async function handleApprovalAction(id: string, action: "approve" | "reject") {
    setErrorMsg(null);
    setThinking(true);
    try {
      if (action === "approve") {
        await api.approve(id);
      } else {
        await api.reject(id);
      }
      await refreshAll();
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setThinking(false);
    }
  }

  async function handlePlayDemo() {
    setErrorMsg(null);
    setThinking(true);
    setChangedBookingIds(new Set());
    setLastChurn(null);
    setDemoLog([]);

    try {
      if (health?.mode === "DEMO_MODE") {
        await api.demoReset();
        setDemoLog((prev) => [...prev, "1. World reset (seed=42, Mon 2026-12-14)"]);
      } else {
        setDemoLog((prev) => [...prev, "1. Live local world ready"]);
      }

      const mainReq =
        "Deep clean the kitchen Saturday morning, laundry Tuesdays and Fridays, cook dinner for 4 on weekdays";
      setSelectedHh("HH1");
      setRequestText(mainReq);
      const reqRes = await api.submitRequest("HH1", mainReq);
      setRequestResult(reqRes);
      setDemoLog((prev) => [
        ...prev,
        `2. Main request -> ${reqRes.outcome} (${reqRes.bookings.length} bookings, ${reqRes.approvals.length} pending approvals)`,
      ]);

      // Sick day with ambiguous "Priya" -> CLARIFY "which Priya?"
      setDisruptionText("Priya called in sick today");
      const ambigRes = await api.submitDisruption("Priya called in sick today");
      setDisruptionResult(ambigRes);
      setDemoLog((prev) => [
        ...prev,
        `3. "Priya called in sick today" -> ${ambigRes.outcome}: ${ambigRes.clarifying_question ?? ""}`,
      ]);

      // Clarified "Priya S" -> ASSIGN with churn: 0
      setDisruptionText("Priya S called in sick today");
      const exactRes = await api.submitDisruption("Priya S called in sick today");
      setDisruptionResult(exactRes);
      setChangedBookingIds(new Set(exactRes.changed_booking_ids));
      setLastChurn(exactRes.churn);
      setDemoLog((prev) => [
        ...prev,
        `4. Clarified "Priya S" -> ${exactRes.outcome}, changed=${exactRes.changed_booking_ids.join(", ")}, churn=${exactRes.churn}`,
      ]);

      // Approve the first pending approval
      const apList = await api.approvals();
      const firstPending = apList.approvals.find((a) => a.status === "pending");
      if (firstPending) {
        await api.approve(firstPending.id);
        setDemoLog((prev) => [
          ...prev,
          `5. Approved ${firstPending.id} (${firstPending.change_summary})`,
        ]);
      }

      await refreshAll();
      setDemoLog((prev) => [...prev, "6. Outbox notifications updated"]);
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setThinking(false);
    }
  }

  return (
    <div className="app-shell">
      <header className="top-bar">
        <div>
          <h1>HomeOps Dispatcher</h1>
          <p className="subtitle">Bengaluru Household-Help Scheduling &amp; Disruption Console</p>
        </div>
        <div className="top-actions">
          {thinking && (
            <span className="thinking-pill" data-testid="thinking-indicator">
              thinking...
            </span>
          )}
          {health && (
            <span className={`mode-pill ${health.mode === "DEMO_MODE" ? "demo" : "live"}`}>
              {health.mode}
            </span>
          )}
          <button
            type="button"
            className="btn-primary"
            onClick={handlePlayDemo}
            disabled={thinking || !health}
          >
            Play demo
          </button>
        </div>
      </header>

      {waking && (
        <div className="wake-banner" role="status">
          Waking the demo server. It sleeps when idle, so this can take about a minute.
        </div>
      )}

      {errorMsg && (
        <div className="error-banner" role="alert">
          {errorMsg}
        </div>
      )}

      {demoLog.length > 0 && (
        <section className="demo-story-bar" data-testid="demo-story-log">
          <strong>Demo story:</strong>{" "}
          {demoLog.map((line, i) => (
            <span key={i} className="demo-step-pill">
              {line}
            </span>
          ))}
        </section>
      )}

      <main className="three-panels">
        {/* Panel 1: Household */}
        <section className="panel" data-testid="household-panel">
          <h2>Household</h2>
          <form onSubmit={handleSubmitRequest} className="stack-form">
            <label>
              Select household
              <select
                value={selectedHh}
                onChange={(e) => setSelectedHh(e.target.value)}
                aria-label="Household"
              >
                {(schedule?.households ?? []).map((hh) => (
                  <option key={hh.id} value={hh.id}>
                    {hh.id} — {hh.name} ({hh.area})
                  </option>
                ))}
              </select>
            </label>

            <label>
              Request (English or Hinglish)
              <textarea
                rows={3}
                value={requestText}
                onChange={(e) => setRequestText(e.target.value)}
                placeholder="e.g. Deep clean the kitchen Saturday morning..."
              />
            </label>

            <button type="submit" className="btn-secondary" disabled={thinking}>
              Send request
            </button>
          </form>

          {requestResult && (
            <div className="result-card" data-testid="request-outcome">
              <div className="result-header">
                <span className={`outcome-badge ${requestResult.outcome.toLowerCase()}`}>
                  {requestResult.outcome}
                </span>
                <span className="muted-sm">trace: {requestResult.trace_id}</span>
              </div>

              {requestResult.demo_note && (
                <p className="demo-note">{requestResult.demo_note}</p>
              )}

              {requestResult.outcome === "ASSIGN" && (
                <ul className="compact-list">
                  {requestResult.tasks.map((t) => (
                    <li key={t.id}>
                      <strong>{t.type.replace("_", " ")}</strong>
                      {t.details ? ` (${t.details})` : ""} — {t.duration_min}m (
                      {fmtTimeRange(t.window_start, t.window_end)})
                    </li>
                  ))}
                </ul>
              )}

              {requestResult.outcome === "CLARIFY" && (
                <p className="clarify-box">{requestResult.clarifying_question}</p>
              )}

              {requestResult.outcome === "REFUSE" && (
                <p className="refuse-box">{requestResult.refusal_reason}</p>
              )}
            </div>
          )}
        </section>

        {/* Panel 2: Schedule */}
        <section className="panel panel-schedule" data-testid="schedule-panel">
          <div className="panel-title-row">
            <h2>Schedule ({schedule?.week_start ?? "2026-12-14"})</h2>
            <div className="legend-row">
              {lastChurn !== null && (
                <span className="churn-badge" data-testid="churn-badge">
                  churn: {lastChurn}
                </span>
              )}
              <span className="legend-item">
                <span className="swatch pending" /> pending_approval
              </span>
              <span className="legend-item">
                <span className="swatch changed" /> changed
              </span>
            </div>
          </div>

          <div className="schedule-table-wrap">
            <table className="schedule-grid">
              <thead>
                <tr>
                  <th>Helper</th>
                  {WEEKDAYS.map((d) => (
                    <th key={d}>{d}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {(schedule?.helpers ?? []).map((helper) => {
                  const byDay: ScheduleBookingItem[][] = [[], [], [], [], [], [], []];
                  for (const b of helper.bookings) {
                    if (b.status === "cancelled") continue;
                    const idx = istDayIndex(b.start);
                    if (idx >= 0 && idx < 7) {
                      byDay[idx].push(b);
                    }
                  }
                  return (
                    <tr key={helper.helper_id}>
                      <td className="helper-cell">
                        <strong>{helper.name}</strong>
                        <div className="muted-xs">
                          {helper.helper_id} · {helper.areas.join(", ")}
                        </div>
                      </td>
                      {byDay.map((dayBookings, dIdx) => (
                        <td key={dIdx} className="day-cell">
                          {dayBookings.map((b) => {
                            const isPending = b.status === "pending_approval";
                            const isChanged = changedBookingIds.has(b.id);
                            const bg = HOUSEHOLD_COLORS[b.household_id] ?? "#e2e8f0";
                            return (
                              <div
                                key={b.id}
                                className={`booking-chip ${isPending ? "pending" : ""} ${isChanged ? "changed" : ""}`}
                                style={{ backgroundColor: bg }}
                                title={`${b.id}: ${b.household_name} (${b.status})`}
                              >
                                <div className="chip-top">
                                  <span>{b.household_id}</span>
                                  <span>{fmtTimeRange(b.start, b.end)}</span>
                                </div>
                                <div className="chip-task">
                                  {(b.task_type ?? "task").replace("_", " ")}
                                </div>
                              </div>
                            );
                          })}
                        </td>
                      ))}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>

        {/* Panel 3: Ops */}
        <section className="panel" data-testid="ops-panel">
          <h2>Ops</h2>

          <form onSubmit={handleSubmitDisruption} className="stack-form">
            <label>
              Same-day disruption
              <input
                type="text"
                value={disruptionText}
                onChange={(e) => setDisruptionText(e.target.value)}
                placeholder="e.g. Priya S called in sick today"
              />
            </label>
            <button type="submit" className="btn-secondary" disabled={thinking}>
              Handle disruption
            </button>
          </form>

          {disruptionResult && (
            <div className="result-card" data-testid="disruption-outcome">
              <div className="result-header">
                <span className={`outcome-badge ${disruptionResult.outcome.toLowerCase()}`}>
                  {disruptionResult.outcome}
                </span>
                {disruptionResult.outcome === "ASSIGN" && (
                  <span className="churn-badge">churn: {disruptionResult.churn}</span>
                )}
              </div>
              {disruptionResult.clarifying_question && (
                <p className="clarify-box">{disruptionResult.clarifying_question}</p>
              )}
              {disruptionResult.refusal_reason && (
                <p className="refuse-box">{disruptionResult.refusal_reason}</p>
              )}
            </div>
          )}

          <div className="sub-section" data-testid="approvals-queue">
            <h3>Approvals Queue ({approvals.filter((a) => a.status === "pending").length} pending)</h3>
            {approvals.length === 0 ? (
              <p className="muted-sm">No approval requests yet.</p>
            ) : (
              <ul className="cards-list">
                {approvals.map((apr) => (
                  <li key={apr.id} className={`item-card ${apr.status}`}>
                    <div className="item-top">
                      <strong>{apr.id}</strong>
                      <span className={`status-pill ${apr.status}`}>{apr.status}</span>
                    </div>
                    <p className="item-summary">{apr.change_summary}</p>
                    <p className="muted-xs">
                      {apr.reasons.map((r) => REASON_PLAIN_WORDS[r] ?? r).join(" · ")}
                    </p>
                    {apr.status === "pending" && (
                      <div className="btn-row">
                        <button
                          type="button"
                          className="btn-approve"
                          onClick={() => handleApprovalAction(apr.id, "approve")}
                          disabled={thinking}
                        >
                          Approve
                        </button>
                        <button
                          type="button"
                          className="btn-reject"
                          onClick={() => handleApprovalAction(apr.id, "reject")}
                          disabled={thinking}
                        >
                          Reject
                        </button>
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="sub-section" data-testid="outbox-feed">
            <h3>Outbox Messages ({outbox.length})</h3>
            {outbox.length === 0 ? (
              <p className="muted-sm">No household messages sent yet.</p>
            ) : (
              <ul className="cards-list">
                {outbox.map((msg) => (
                  <li key={msg.id} className="outbox-bubble">
                    <div className="item-top">
                      <strong>
                        {msg.household_id} ({msg.language})
                      </strong>
                      <span className="muted-xs">{msg.id}</span>
                    </div>
                    <p>{msg.text}</p>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </section>
      </main>

      <footer className="footer-bar">
        Mode: <strong>{health?.mode ?? "loading..."}</strong>
        {health?.note ? ` · ${health.note}` : ""}
      </footer>
    </div>
  );
}
export default App;
