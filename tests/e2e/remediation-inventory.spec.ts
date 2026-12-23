import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ serviceWorkers: "block", reducedMotion: "reduce" });

for (const colorScheme of ["light", "dark"] as const) {
  test(`Mobile inventory tabs remain readable in ${colorScheme}`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
    await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
    const item = { number: 1, title: "Test the queue", repository: "example/demo", url: "https://example.org/1" };
    const data = Object.assign(overviewResponses("healthy"), {
      "/api/agent-remediation/config": { providers: {}, availability: {} },
      "/api/providers/registry": { providers: [] },
      "/api/runs/enriched": { workflow_runs: [] },
      "/api/issues": { items: [item], errors: [], total: 1 },
      "/api/prs": { items: [{ ...item, title: "Update checks" }], errors: [], total: 1 },
    });
    await page.route("**/api/**", route =>
      route.fulfill({ json: data[new URL(route.request().url()).pathname] ?? {} }),
    );
    await page.goto("/work/remediation");
    const group = page.getByRole("radiogroup", { name: "Remediation subtabs" });
    await group.getByRole("radio", { name: "PRs", exact: true }).click();
    await expect(page.getByRole("button", { name: /Open PR: Update checks/ })).toBeVisible();
    await page.keyboard.press("ArrowRight");
    await expect(group.getByRole("radio", { name: "Issues" })).toBeChecked();
    await expect(group.getByRole("radio", { name: "Issues" })).toBeFocused();
    await expect(group.getByRole("radio", { name: "Issues" })).toHaveCSS("outline-style", "solid");
    await expect(page.getByRole("button", { name: /Open issue: Test the queue/ })).toBeVisible();
    const scan = await new AxeBuilder({ page }).analyze();
    expect(scan.violations.filter(v => v.impact === "critical" || v.impact === "serious")
      .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
  });
}
