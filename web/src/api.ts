export type AgentOutcome = "ASSIGN" | "REFUSE" | "CLARIFY";

export interface Household {
  id: string;
  name: string;
  area: string;
  address_label: string;
}

export interface TaskItem {
  id: string;
  household_id: string;
  type: string;
  details: string;
  duration_min: number;
  window_start: string;
  window_end: string;
  people_count?: number | null;
}

export interface BookingItem {
  id: string;
  task_id: string;
  helper_id: string;
  start: string;
  end: string;
  status: "planned" | "cancelled" | "pending_approval";
}

export interface ApprovalRequest {
  id: string;
  change_summary: string;
  reasons: string[];
  status: "pending" | "approved" | "rejected";
  proposed_bookings: BookingItem[];
}

export interface OutboxMessage {
  id: string;
  household_id: string;
  text: string;
  language: "en" | "hinglish";
  created_at: string;
  related_booking_ids: string[];
}

export interface RequestAgentResponse {
  outcome: AgentOutcome;
  tasks: TaskItem[];
  bookings: BookingItem[];
  approvals: ApprovalRequest[];
  messages: OutboxMessage[];
  refusal_reason?: string | null;
  clarifying_question?: string | null;
  trace_id: string;
  demo_note?: string | null;
}

export interface DisruptionAgentResponse extends RequestAgentResponse {
  affected_booking_ids: string[];
  changed_booking_ids: string[];
  churn: number;
  before_bookings: BookingItem[];
  after_bookings: BookingItem[];
}

export interface ScheduleBookingItem {
  id: string;
  task_id: string;
  task_type: string | null;
  details: string;
  household_id: string;
  household_name: string;
  start: string;
  end: string;
  status: "planned" | "cancelled" | "pending_approval";
}

export interface HelperScheduleRow {
  helper_id: string;
  name: string;
  skills: string[];
  areas: string[];
  daily_cap_minutes: number;
  bookings: ScheduleBookingItem[];
}

export interface ScheduleResponse {
  week_start: string;
  helpers: HelperScheduleRow[];
  households: Household[];
}

export interface HealthResponse {
  status: string;
  mode: "LIVE_MODE" | "DEMO_MODE";
  model: string;
  model_reachable: boolean;
  note: string;
}

const API_BASE =
  (import.meta.env.VITE_API_BASE_URL as string | undefined) || "http://127.0.0.1:8000";

export const IS_HOSTED_API = !/^https?:\/\/(localhost|127\.0\.0\.1)(:|\/|$)/.test(API_BASE);

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`HTTP ${res.status}: ${text}`);
  }
  return (await res.json()) as T;
}

export const api = {
  health: () => apiFetch<HealthResponse>("/health"),
  schedule: (weekStart = "2026-12-14") =>
    apiFetch<ScheduleResponse>(`/schedule?week_start=${encodeURIComponent(weekStart)}`),
  submitRequest: (householdId: string, text: string) =>
    apiFetch<RequestAgentResponse>("/requests", {
      method: "POST",
      body: JSON.stringify({ household_id: householdId, text }),
    }),
  submitDisruption: (text: string, referenceTime = "2026-12-14T07:00:00+05:30") =>
    apiFetch<DisruptionAgentResponse>("/disruptions", {
      method: "POST",
      body: JSON.stringify({ text, reference_time: referenceTime }),
    }),
  approvals: () => apiFetch<{ approvals: ApprovalRequest[] }>("/approvals"),
  approve: (id: string) =>
    apiFetch<{ committed: boolean; message: string }>(`/approvals/${id}/approve`, {
      method: "POST",
    }),
  reject: (id: string) =>
    apiFetch<{ committed: boolean; message: string }>(`/approvals/${id}/reject`, {
      method: "POST",
    }),
  outbox: (householdId?: string) =>
    apiFetch<{ messages: OutboxMessage[] }>(
      householdId ? `/outbox?household_id=${encodeURIComponent(householdId)}` : "/outbox",
    ),
  demoReset: () => apiFetch<{ ok: boolean }>("/demo/reset", { method: "POST" }),
};
