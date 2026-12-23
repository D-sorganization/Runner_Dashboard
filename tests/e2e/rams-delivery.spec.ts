import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ hasTouch: true, reducedMotion: "reduce", serviceWorkers: "block" });
for (const width of [390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Delivery ${width} ${colorScheme}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      const until = "2026-01-02T00:00:00Z";
      await page.clock.setFixedTime(new Date(until));
      const data = overviewResponses("healthy");
      const hourly_repos: Record<string, object> = {};
      const hourly_buckets = Array.from({ length: 24 }, (_, i) => {
        const hour_start = "2026-01-01T" + String(i).padStart(2, "0") + ":00:00Z";
        hourly_repos[hour_start] = { Build: i % 5, Web: i % 3, Tools: 1 };
        const stage_seconds = Object.fromEntries([7, 1, 5, 2, 3, 6, 4].map(id =>
          [id, i === 21 && id === 2 ? null : id === 1 && i === 22 ? 0 : 90 * (id + i % id)]));
        return { hour_start, merges: 1 + i % 5 + i % 3, median_cycle_seconds: 3600 + i * 20, stage_seconds };
      }).filter((_, i) => i !== 6);
      data["/api/v1/metrics/summary"] = { until, hourly_buckets, hourly_repos, weekly_trends: [],
        pr_drill_down: [], summary: { prs: 100, merged: 90 }, groupings: { by_role: [] } };
      await page.route("**/api/**", r => r.fulfill({ json: data[new URL(r.request().url()).pathname] ?? {} }));
      await page.goto("/fleet/insights");
      const shot = () => page.screenshot({ path: info.outputPath("delivery.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      const delivery = page.getByRole("tab", { name: "Delivery" });
      if (width === 390) {
        await expect(page.getByRole("heading", { name: "Reports", exact: true })).toBeVisible();
        const durations = page.getByRole("tab", { name: "Durations" });
        await durations.click();
        await expect(page.getByText("Tracked workflows", { exact: true })).toBeVisible();
        await page.getByRole("tab", { name: "Reports", exact: true }).click();
        await expect(page.getByRole("heading", { name: "Reports", exact: true })).toBeVisible();
      }
      await delivery.click({ timeout: 7000 });
      await expect(page.getByTestId("delivery-metrics-panel")).toBeVisible();
      await shot();
      const plot = page.getByRole("slider", { name: "Cycle hours by stage" });
      await plot.focus({ timeout: 4000 });
      await page.keyboard.press("End");
      await page.keyboard.press("ArrowLeft");
      const tip = page.getByRole("tooltip");
      await expect(tip).toContainText("Active work 0h");
      await page.keyboard.press("ArrowLeft");
      await expect(tip).toContainText("Queue wait unavailable");
      await expect(tip.locator("li")).toHaveCount(7);
      await plot.tap({ position: { x: 4, y: 70 } });
      await expect(tip).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(tip).toBeHidden();
      const toggle = page.getByRole("button", { name: /Rework loop/ });
      await toggle.tap();
      await expect(toggle).toHaveAttribute("aria-pressed", "false");
      await expect(page.getByRole("table", { name: "Hourly delivery data" }).locator("tbody tr")).toHaveCount(24);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
    });
  }
}
