import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ hasTouch: true, serviceWorkers: "block", reducedMotion: "reduce" });

for (const width of [390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Durations ${width} ${colorScheme}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-10T12:00:00Z"));
      const data = overviewResponses("healthy");
      data["/api/reports"] = { reports: [] };
      data["/api/stats/workflows"] = { rows: [{
        repo: "Sample", workflow_name: "Build", count: 20, success_rate: 95,
        p50_duration: 90, p95_duration: 210, p50_queued: 8, p95_queued: null,
      }] };
      data["/api/stats/workflows/timeseries"] = {
        series: [1, 2, 3, 4, 6, 7, 8, 9].map((day, i) => ({
          t: "2026-01-0" + day + "T00:00:00Z",
          p50_duration: [78, 90, null, 0, 90, 64, 119, 81][i],
          p95_duration: [160, 210, 145, 204, 173, 150, 241, 181][i],
        })),
      };
      await page.route("**/api/**", r => r.fulfill({ json: data[new URL(r.request().url()).pathname] ?? {} }));
      await page.goto("/fleet/insights");
      const shot = () => page.screenshot({ path: info.outputPath("durations.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      const durations = page.getByRole("tab", { name: "Durations" });
      if (width === 390) {
        await expect(page.getByRole("heading", { name: "Reports", exact: true })).toBeVisible();
        if (!await durations.count()) await shot();
      }
      await durations.click({ timeout: 10000 });
      await page.getByRole("button", { name: "Trend" }).click();
      await expect(page.locator("main svg").filter({ has: page.locator("circle") }).last()).toBeVisible();
      await shot();
      const chart = page.getByRole("slider", { name: "Workflow duration by day" });
      await expect(chart).toBeFocused();
      await expect(chart).toHaveCSS("outline-style", "solid");
      expect(await page.getByRole("button", { name: "Close", exact: true }).last()
        .evaluate(b => b.scrollWidth <= b.clientWidth && getComputedStyle(b).whiteSpace === "nowrap")).toBe(true);
      await page.keyboard.press("Home");
      await page.keyboard.press("ArrowRight");
      await page.keyboard.press("ArrowRight");
      await expect(chart).toHaveAttribute("aria-valuetext", /01-03.*P50 unavailable.*P95/);
      await page.keyboard.press("ArrowRight");
      await expect(chart).toHaveAttribute("aria-valuetext", /01-04.*P50 0s/);
      await page.keyboard.press("ArrowRight");
      await expect(chart).toHaveAttribute("aria-valuetext", /01-05.*P50 unavailable.*P95 unavailable/);
      await chart.tap({ position: { x: 2, y: 50 } });
      await expect(chart).toHaveAttribute("aria-valuetext", /01-01.*P50/);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
    });
  }
}
