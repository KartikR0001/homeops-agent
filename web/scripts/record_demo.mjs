// Records docs/demo.gif: the scripted demo, one step at a time, with a caption per step.
// Start the API with DEMO_MODE=1 (port 8000) and `npm run dev` first. Needs ffmpeg.
// Usage (from web/): node scripts/record_demo.mjs
import { chromium } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

const OUT = path.resolve(import.meta.dirname, "../../docs/demo.gif");
const FRAMES = mkdtempSync(path.join(tmpdir(), "homeops-demo-"));
const shots = []; // { file, seconds }

// Below 1150px the panels stack, so each one is wide enough to read in the README.
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 900, height: 600 } });

async function shot(caption, testId, seconds, box = null) {
  await page.evaluate(
    ({ caption, testId, box }) => {
      let bar = document.getElementById("rec-caption");
      if (!bar) {
        bar = document.createElement("div");
        bar.id = "rec-caption";
        bar.style.cssText =
          "position:fixed;left:0;right:0;bottom:0;padding:14px 20px;background:#0f172a;" +
          "color:#fff;font:600 19px system-ui;z-index:9999";
        document.body.append(bar);
        document.body.style.paddingBottom = "600px";
      }
      bar.textContent = caption;
      const el = box
        ? document.querySelector(box)
        : document.querySelector(`[data-testid="${testId}"]`);
      window.scrollTo(0, el.getBoundingClientRect().top + window.scrollY - 12);
    },
    { caption, testId, box },
  );
  const file = path.join(FRAMES, `${String(shots.length).padStart(2, "0")}.png`);
  await page.screenshot({ path: file });
  shots.push({ file, seconds });
}

const idle = () => page.getByTestId("thinking-indicator").waitFor({ state: "hidden" });

await fetch("http://127.0.0.1:8000/demo/reset", { method: "POST" });
await page.goto("http://127.0.0.1:5173");
await page.getByRole("banner").getByText("DEMO_MODE").waitFor();

await shot("1. A household writes a request (scripted demo, no model running)", "household-panel", 3.5);
await page.getByRole("button", { name: "Send request" }).click();
await page.getByTestId("request-outcome").waitFor();
await idle();
await shot("2. It becomes dated tasks", "household-panel", 3);
await shot("3. Helpers are assigned for the week", "schedule-panel", 3.5);

const report = page.getByPlaceholder("e.g. Priya S called in sick today");
await report.fill("Priya called in sick today");
await page.getByRole("button", { name: "Handle disruption" }).click();
await page.getByTestId("disruption-outcome").getByText("CLARIFY").waitFor();
await idle();
await shot("4. “Priya called in sick”: there are two Priyas, so it asks", "ops-panel", 4);

await report.fill("Priya S called in sick today");
await page.getByRole("button", { name: "Handle disruption" }).click();
await page.getByTestId("disruption-outcome").getByText("ASSIGN").waitFor();
await idle();
await shot("5. Priya S's Monday visit is reassigned. Nothing else moves (churn 0)", "schedule-panel", 3.5);
// Start two rows above the changed booking, so its row is clearly on screen.
await page.evaluate(() => {
  const row = document.querySelector(".booking-chip.changed").closest("tr");
  row.previousElementSibling.previousElementSibling.id = "rec-changed";
});
await shot("6. Sunita takes the same slot (orange outline)", "", 3.5, "#rec-changed");
await shot("7. A helper new to this home needs a person to approve", "approvals-queue", 3);
await page.getByRole("button", { name: "Approve" }).first().click();
await page.getByTestId("approvals-queue").getByText("approved", { exact: true }).waitFor();
await idle();
await shot("8. Approved", "approvals-queue", 2);
await shot(
  "9. The household gets a message about the change",
  "",
  4,
  '[data-testid="outbox-feed"] > :last-child',
);
await browser.close();

const inputs = shots.flatMap((s) => ["-loop", "1", "-t", String(s.seconds), "-i", s.file]);
const streams = shots.map((_, i) => `[${i}:v]`).join("");
execFileSync("ffmpeg", [
  "-loglevel", "error", "-y", ...inputs,
  "-filter_complex",
  `${streams}concat=n=${shots.length}:v=1,fps=2,split[a][b];[a]palettegen[p];[b][p]paletteuse=dither=none`,
  OUT,
]);
rmSync(FRAMES, { recursive: true });
console.log(`wrote ${OUT}`);
