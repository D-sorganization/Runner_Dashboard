import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ reducedMotion: "reduce", serviceWorkers: "block" });

for (const width of [390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Triage ${width} ${colorScheme}`, async ({ page }, info) => {
      const mobile = width === 390;
      await page.setViewportSize({ width, height: mobile ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = overviewResponses("healthy");
      const workflow_runs = [{ id: 42, name: "Build checks", head_branch: "fix/tests", conclusion: "failure",
        repository: { name: "Example" }, created_at: "2026-01-01T11:52:00Z", html_url: "https://example.org/42" }];
      const config = { policy: { default_provider: "codex_cli", max_same_failure_attempts: 3 },
        providers: { codex_cli: { label: "Codex CLI" } },
        availability: { codex_cli: { available: true, status: "ready" } } };
      Object.assign(data, {
        "/api/agent-remediation/config": config,
        "/api/agent-remediation/workflows": { workflows: [] },
        "/api/agent-remediation/history": { history: [] },
        "/api/agent-remediation/plan": { decision: { accepted: true, provider_id: "codex_cli" } },
        "/api/providers/registry": { schema_version: "1.0.0", auth_kinds: [], task_classes: [], capabilities: [],
          providers: [{ id: "codex-cli", dashboard_id: "codex_cli", label: "Codex CLI",
            auth_mode: "github_app", resource: "runner", enabled: true }] },
        "/api/runs/enriched": { workflow_runs }, "/api/runs": { workflow_runs },
        "/api/prs": { items: [] }, "/api/issues": { items: [] },
      });
      const writes: string[] = [];
      await page.route("**/api/**", r => {
        const path = new URL(r.request().url()).pathname;
        if (r.request().method() !== "GET" && !["/api/metrics/web-vitals", "/api/usage/page-view"].includes(path)) writes.push(path);
        return r.fulfill({ json: data[path] ?? {} });
      });
      await page.goto("/work/remediation");
      if (mobile) await page.getByRole("button", { name: /Failed run: Build checks/ }).click();
      else await expect(page.getByText("Manual Dispatch", { exact: true })).toBeVisible();
      const fix = page.getByTestId("fix-failed-run");
      await page.screenshot({ path: info.outputPath("triage.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      await expect(fix).toBeVisible({ timeout: 3000 });
      const action = mobile ? fix : page.getByRole("button", { name: /Preview/ }).first();
      await expect(action).toContainText("RECOMMENDED", { timeout: 2000 });
      const ink = colorScheme === "dark" ? "rgb(236, 235, 231)" : "rgb(28, 28, 26)";
      await expect(action).toHaveCSS("background-color", ink);
      await action.focus();
      await page.keyboard.press("Shift+Tab");
      await page.keyboard.press("Tab");
      await expect(action).toBeFocused();
      await expect(action).toHaveCSS("outline-style", "solid");
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      if (!mobile) {
        await expect(fix).toBeDisabled();
        await action.press("Enter");
        await expect(fix).toBeEnabled();
        await expect(fix).toHaveCSS("background-color", ink);
      }
      expect(writes).toEqual(mobile ? [] : ["/api/agent-remediation/plan"]);
    });
  }
}
