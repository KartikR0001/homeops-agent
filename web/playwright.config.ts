import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./tests",
  timeout: 60_000,
  use: {
    baseURL: "http://127.0.0.1:5173",
    viewport: { width: 1440, height: 920 },
  },
  webServer: [
    {
      command:
        "DEMO_MODE=1 DATABASE_URL=sqlite:///./homeops_e2e.db ../.venv/bin/uvicorn api.main:app --host 127.0.0.1 --port 8000",
      cwd: ".",
      url: "http://127.0.0.1:8000/health",
      reuseExistingServer: true,
      timeout: 30_000,
    },
    {
      command: "npm run dev -- --host 127.0.0.1 --port 5173",
      cwd: ".",
      url: "http://127.0.0.1:5173",
      reuseExistingServer: true,
      timeout: 30_000,
    },
  ],
});
