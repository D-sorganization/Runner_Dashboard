import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ serviceWorkers: "block" });
for (const width of [390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Operations ${width} ${colorScheme}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = overviewResponses("healthy");
      Object.assign(data, {
        "/api/deployment/state": { expected_version: "4.10.0", machines: [],
          rollout_state: { status: "drift", machines_attention: 2 } },
        "/api/fleet/orchestration": { machines: [], audit_log: [] },
        "/api/orchestrator/queue": { enabled: true, mode: "paused", active_leases: 3, reserved_slots: 0,
          capacity: { idle_runners: 3, online_runners: 6, busy_runners: 3, total_runners: 8 },
          provider_mix: {}, work: { planned: 2, active: 3, blocked: 0 }, budget: { spent_usd: 0, limit_usd: 0 } },
        "/api/ci/metrics": { rows: [], available: false },
        "/api/fleet/schedule": { state: { online: 6, desired: 8 }, config: { schedules: [] } },
        "/api/scheduled-workflows": { scheduled_workflow_count: 12, repositories: [] },
        "/api/diagnostics/summary": { is_drifted: false, dashboard_memory_mb: 256 },
      });
      await page.route("**/api/**", r => r.fulfill({ json: data[new URL(r.request().url()).pathname] ?? {} }));
      await page.goto("/fleet/operations");
      const area = page.getByRole("banner", { name: "Operations Overview and Navigation" });
      await expect(area).toContainText("6/8 online");
      await expect(area).toContainText("paused");
      await expect(area).toContainText("256 MB");
      await page.screenshot({ path: info.outputPath("inspector.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      await expect(area.getByRole("status")).toHaveText("Attention 2", { timeout: 1500 });
      await expect(area.getByRole("status")).toHaveAttribute("aria-live", "polite");
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      for (const button of await area.getByRole("button").all()) {
        const size = (await button.boundingBox())!;
        expect(Math.min(size.width, size.height)).toBeGreaterThanOrEqual(44);
      }
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      await area.getByRole("button", { name: /2 runners short/ }).focus();
      await page.keyboard.press("Enter");
      await expect(page.locator("#runner-hours")).toBeFocused();
      await expect(page.locator("#runner-hours")).toHaveCSS("outline-style", "solid");
      const refresh = (section: string) =>
        page.locator(section).getByRole("button", { name: "Refresh", exact: true }).first().click();
      data["/api/deployment/git-drift"] = { is_drifted: true };
      await refresh("#diagnostics");
      await expect(area.getByRole("status")).toHaveText("Attention 3");
      await page.route("**/api/diagnostics/summary", r => r.fulfill({ status: 503, json: {} }));
      await refresh("#diagnostics");
      await expect.soft(page.locator("#diagnostics")).toContainText("Failed to load diagnostics");
      await expect.soft(area).toContainText("Partial report");
      const runners = page.locator("#runner-hours");
      await expect.soft(runners).toContainText("Below desired capacity");
      await page.route("**/api/fleet/schedule", r => r.fulfill({ json: { state: { available: false, online: 2, desired: 4 } } }), { times: 1 });
      await refresh("#runner-hours");
      await expect(area).toContainText("—/— online");
      await expect(runners).not.toContainText("Below desired capacity");
      await refresh("#runner-hours");
      await expect(area).toContainText("2 runners short");
      await page.route("**/api/fleet/schedule", r => r.fulfill({ status: 503, json: {} }));
      await refresh("#runner-hours");
      await expect(runners).toContainText("Failed to load runner hours");
      await expect(area.getByRole("status")).toHaveText("Attention 1");
      await expect(area).toContainText("Partial report");
      await expect(area).not.toContainText("runners short");
      data["/api/deployment/state"] = { machines: [{ name: "A" }, { name: "B" }], rollout_state: { machines_attention: 2 } };
      await refresh("#deploy");
      const target = page.getByLabel("Target machine");
      await target.selectOption("B");
      await page.route("**/api/deployment/state", r => r.fulfill({ status: 503, json: {} }));
      await refresh("#deploy");
      await expect(area.getByRole("status")).toHaveText("Attention unknown");
      await page.getByLabel("Deploy action", { exact: true }).fill("example");
      await page.getByLabel("Confirm action", { exact: true }).check();
      await expect.soft(target).toHaveValue("B");
      await expect(page.getByRole("button", { name: "Execute Deploy" })).toBeDisabled();
    });
  }
}
