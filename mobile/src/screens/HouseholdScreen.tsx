import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityIndicator,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native";
import { mobileApi, type OutboxMessage, type RequestAgentResponse, type ScheduleBookingItem } from "../api";

export function HouseholdScreen() {
  const [householdId] = useState("HH1");
  const [text, setText] = useState("Clean the kitchen on Wednesday morning");
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<RequestAgentResponse | null>(null);
  const [bookings, setBookings] = useState<Array<ScheduleBookingItem & { helperName: string }>>([]);
  const [messages, setMessages] = useState<OutboxMessage[]>([]);

  const loadData = useCallback(async () => {
    const [sched, ob] = await Promise.all([mobileApi.schedule(), mobileApi.outbox(householdId)]);
    const hhBookings: Array<ScheduleBookingItem & { helperName: string }> = [];
    for (const h of sched.helpers) {
      for (const b of h.bookings) {
        if (b.household_id === householdId && b.status !== "cancelled") {
          hhBookings.push({ ...b, helperName: h.name });
        }
      }
    }
    setBookings(hhBookings);
    setMessages(ob.messages);
  }, [householdId]);

  useEffect(() => {
    loadData().catch(() => {});
  }, [loadData]);

  async function handleSend() {
    if (!text.trim()) return;
    setLoading(true);
    try {
      const res = await mobileApi.submitRequest(householdId, text);
      setResult(res);
      await loadData();
    } finally {
      setLoading(false);
    }
  }

  return (
    <ScrollView contentContainerStyle={styles.container}>
      <Text style={styles.heading}>Household ({householdId})</Text>
      <TextInput
        style={styles.input}
        value={text}
        onChangeText={setText}
        multiline
        placeholder="Type request in English or Hinglish..."
      />
      <Pressable style={styles.button} onPress={handleSend} disabled={loading}>
        <Text style={styles.buttonText}>{loading ? "Thinking..." : "Send Request"}</Text>
      </Pressable>

      {loading && <ActivityIndicator style={{ marginTop: 8 }} />}
      {result && (
        <View style={styles.card}>
          <Text style={styles.badge}>Outcome: {result.outcome}</Text>
          {result.clarifying_question ? <Text>{result.clarifying_question}</Text> : null}
          {result.refusal_reason ? <Text>{result.refusal_reason}</Text> : null}
        </View>
      )}

      <Text style={styles.subheading}>This Week&apos;s Bookings ({bookings.length})</Text>
      {bookings.map((b) => (
        <View key={b.id} style={styles.card}>
          <Text style={styles.bold}>
            {b.task_type ?? "task"} · {b.helperName}
          </Text>
          <Text style={styles.meta}>
            {b.start.slice(0, 16)} ({b.status})
          </Text>
        </View>
      ))}

      <Text style={styles.subheading}>Messages ({messages.length})</Text>
      {messages.map((m) => (
        <View key={m.id} style={styles.msgCard}>
          <Text>{m.text}</Text>
        </View>
      ))}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { padding: 16, gap: 10 },
  heading: { fontSize: 20, fontWeight: "700", color: "#0f172a" },
  subheading: { fontSize: 16, fontWeight: "600", marginTop: 8, color: "#1e293b" },
  input: {
    borderWidth: 1,
    borderColor: "#cbd5e1",
    borderRadius: 8,
    padding: 10,
    minHeight: 70,
    backgroundColor: "#ffffff",
  },
  button: {
    backgroundColor: "#0f172a",
    paddingVertical: 11,
    borderRadius: 8,
    alignItems: "center",
  },
  buttonText: { color: "#ffffff", fontWeight: "600" },
  card: {
    borderWidth: 1,
    borderColor: "#e2e8f0",
    borderRadius: 8,
    padding: 10,
    backgroundColor: "#ffffff",
  },
  msgCard: {
    borderWidth: 1,
    borderColor: "#bbf7d0",
    borderRadius: 8,
    padding: 10,
    backgroundColor: "#f0fdf4",
  },
  badge: { fontWeight: "700", marginBottom: 4 },
  bold: { fontWeight: "600" },
  meta: { color: "#64748b", fontSize: 12 },
});
