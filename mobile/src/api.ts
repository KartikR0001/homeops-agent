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
  bookings: ScheduleBookingItem[];
}

export interface ApprovalRequest {
  id: string;
  change_summary: string;
  reasons: string[];
  status: "pending" | "approved" | "rejected";
}

export interface OutboxMessage {
  id: string;
  household_id: string;
  text: string;
  language: "en" | "hinglish";
}

export interface RequestAgentResponse {
  outcome: "ASSIGN" | "REFUSE" | "CLARIFY";
  refusal_reason?: string | null;
  clarifying_question?: string | null;
  demo_note?: string | null;
}

const API_BASE = process.env.EXPO_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  }
  return (await res.json()) as T;
}

export const mobileApi = {
  schedule: () => apiFetch<{ helpers: HelperScheduleRow[] }>("/schedule?week_start=2026-12-14"),
  submitRequest: (householdId: string, text: string) =>
    apiFetch<RequestAgentResponse>("/requests", {
      method: "POST",
      body: JSON.stringify({ household_id: householdId, text }),
    }),
  outbox: (householdId: string) =>
    apiFetch<{ messages: OutboxMessage[] }>(`/outbox?household_id=${encodeURIComponent(householdId)}`),
  approvals: () => apiFetch<{ approvals: ApprovalRequest[] }>("/approvals"),
  approve: (id: string) => apiFetch(`/approvals/${id}/approve`, { method: "POST" }),
  reject: (id: string) => apiFetch(`/approvals/${id}/reject`, { method: "POST" }),
};
