import React, { useState } from "react";
import { Pressable, SafeAreaView, StyleSheet, Text, View } from "react-native";
import { StatusBar } from "expo-status-bar";
import { HouseholdScreen } from "./src/screens/HouseholdScreen";
import { OpsScreen } from "./src/screens/OpsScreen";

export default function App() {
  const [tab, setTab] = useState<"household" | "ops">("household");

  return (
    <SafeAreaView style={styles.safe}>
      <StatusBar style="dark" />
      <View style={styles.tabs}>
        <Pressable
          style={[styles.tab, tab === "household" && styles.tabActive]}
          onPress={() => setTab("household")}
        >
          <Text style={[styles.tabText, tab === "household" && styles.tabTextActive]}>
            Household
          </Text>
        </Pressable>
        <Pressable
          style={[styles.tab, tab === "ops" && styles.tabActive]}
          onPress={() => setTab("ops")}
        >
          <Text style={[styles.tabText, tab === "ops" && styles.tabTextActive]}>Ops</Text>
        </Pressable>
      </View>
      <View style={{ flex: 1 }}>
        {tab === "household" ? <HouseholdScreen /> : <OpsScreen />}
      </View>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: "#f8fafc" },
  tabs: {
    flexDirection: "row",
    borderBottomWidth: 1,
    borderBottomColor: "#e2e8f0",
    backgroundColor: "#ffffff",
  },
  tab: { flex: 1, paddingVertical: 12, alignItems: "center" },
  tabActive: { borderBottomWidth: 2, borderBottomColor: "#0f172a" },
  tabText: { color: "#64748b", fontWeight: "600" },
  tabTextActive: { color: "#0f172a" },
});
