import React, { useCallback, useEffect, useState } from "react";
import { Pressable, ScrollView, StyleSheet, Text, View } from "react-native";
import { mobileApi, type ApprovalRequest } from "../api";

export function OpsScreen() {
  const [approvals, setApprovals] = useState<ApprovalRequest[]>([]);

  const loadApprovals = useCallback(async () => {
    const res = await mobileApi.approvals();
    setApprovals(res.approvals);
  }, []);

  useEffect(() => {
    loadApprovals().catch(() => {});
  }, [loadApprovals]);

  async function act(id: string, kind: "approve" | "reject") {
    if (kind === "approve") {
      await mobileApi.approve(id);
    } else {
      await mobileApi.reject(id);
    }
    await loadApprovals();
  }

  return (
    <ScrollView contentContainerStyle={styles.container}>
      <Text style={styles.heading}>Ops Approvals Queue</Text>
      {approvals.length === 0 ? (
        <Text style={styles.meta}>No approvals in queue.</Text>
      ) : (
        approvals.map((apr) => (
          <View key={apr.id} style={styles.card}>
            <Text style={styles.bold}>
              {apr.id} · {apr.status.toUpperCase()}
            </Text>
            <Text>{apr.change_summary}</Text>
            <Text style={styles.meta}>{apr.reasons.join(", ")}</Text>
            {apr.status === "pending" && (
              <View style={styles.row}>
                <Pressable style={styles.approveBtn} onPress={() => act(apr.id, "approve")}>
                  <Text style={styles.btnText}>Approve</Text>
                </Pressable>
                <Pressable style={styles.rejectBtn} onPress={() => act(apr.id, "reject")}>
                  <Text style={styles.btnText}>Reject</Text>
                </Pressable>
              </View>
            )}
          </View>
        ))
      )}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { padding: 16, gap: 10 },
  heading: { fontSize: 20, fontWeight: "700", color: "#0f172a" },
  card: {
    borderWidth: 1,
    borderColor: "#e2e8f0",
    borderRadius: 8,
    padding: 12,
    backgroundColor: "#ffffff",
    gap: 4,
  },
  bold: { fontWeight: "700" },
  meta: { color: "#64748b", fontSize: 12 },
  row: { flexDirection: "row", gap: 8, marginTop: 6 },
  approveBtn: { backgroundColor: "#16a34a", paddingHorizontal: 14, paddingVertical: 7, borderRadius: 6 },
  rejectBtn: { backgroundColor: "#dc2626", paddingHorizontal: 14, paddingVertical: 7, borderRadius: 6 },
  btnText: { color: "#ffffff", fontWeight: "600" },
});
