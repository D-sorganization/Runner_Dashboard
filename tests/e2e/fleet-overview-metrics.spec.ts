import { expect, test } from "@playwright/test";

import AxeBuilder from "@axe-core/playwright";

test.use({ serviceWorkers: "block", reducedMotion: "reduce" });

for (const [width, columns] of [[1440, 6], [1280, 6], [1180, 3], [390, 2]]) {
  test(`Fleet metric baselines at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
    const replies: Record<string, unknown> = {
      "/api/events": { events: [] },
      "/api/runners": [{ id: 1, name: "Example", status: "online", busy: false }],
      "/api/fleet/nodes": { nodes: [{ name: "Sample", online: true }] },
      "/api/stats": { queued: 2, success_rate: 30, runs_completed: 10 },
    };
    await page.route("**/api/**", (route) =>
      route.fulfill({ json: replies[new URL(route.request().url()).pathname] ?? {} }),
    );
    await page.goto("/fleet");
    const strip = page.getByRole("region", { name: "Fleet summary" });
    const link = strip.getByRole("link", { name: /Action queue/ });
    await expect(link).toHaveAttribute("href", "/work");
    await expect(strip).toContainText("Just now");
    const metrics = strip.getByRole("definition");
    await expect(metrics).toHaveCount(width === 390 ? 4 : 6);
    const tops = await metrics.evaluateAll(items => items.map(item => item.getBoundingClientRect().top));
    expect(tops.filter(top => top === tops[0])).toHaveLength(columns);
    await expect(metrics.first()).toHaveCSS("font-weight", "300");
    expect(parseFloat(await metrics.first().evaluate(el => getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(30);
    const scan = await new AxeBuilder({ page }).analyze();
    expect(scan.violations.filter(v => v.impact === "critical" || v.impact === "serious")
      .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
    if (width !== 390) {
      await expect(link).toContainText("2 queued");
      await expect(metrics.last()).toHaveCSS("font-weight", "400");
      const bounds = await strip.boundingBox();
      await page.clock.setFixedTime(new Date("2026-01-01T12:14:00Z"));
      await expect(strip).toContainText("Stale · 14m", { timeout: 15000 });
      await expect(link).toContainText("Unavailable");
      expect(await strip.boundingBox()).toEqual(bounds);
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
  });
}
