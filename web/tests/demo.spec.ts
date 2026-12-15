import { expect, test } from "@playwright/test";
import path from "node:path";

test("Play demo runs full story and displays churn badge and outbox message", async ({ page }) => {
  await page.goto("/");

  await expect(page.getByRole("banner").getByText("DEMO_MODE")).toBeVisible();

  const playBtn = page.getByRole("button", { name: "Play demo" });
  await playBtn.click();

  // Wait for the churn: 0 badge and outbox message to appear after the scripted demo completes.
  const churnBadge = page.getByTestId("churn-badge");
  await expect(churnBadge).toBeVisible({ timeout: 25_000 });
  await expect(churnBadge).toHaveText("churn: 0");

  const outboxFeed = page.getByTestId("outbox-feed");
  await expect(outboxFeed).toContainText("Sunita Verma");
  await expect(page.getByTestId("demo-story-log")).toContainText("6. Outbox notifications updated");

  // Save screenshots of each panel when SCREENSHOT_DIR is provided.
  const shotDir = process.env.SCREENSHOT_DIR;
  if (shotDir) {
    await page.screenshot({ path: path.join(shotDir, "full_page.png"), fullPage: true });
    await page.getByTestId("household-panel").screenshot({
      path: path.join(shotDir, "panel_household.png"),
    });
    await page.getByTestId("schedule-panel").screenshot({
      path: path.join(shotDir, "panel_schedule.png"),
    });
    await page.getByTestId("ops-panel").screenshot({
      path: path.join(shotDir, "panel_ops.png"),
    });
  }
});
