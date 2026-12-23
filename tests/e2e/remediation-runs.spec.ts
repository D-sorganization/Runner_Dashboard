import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ reducedMotion: "reduce", serviceWorkers: "block" });

for (const width of [390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Runs ${width} ${colorScheme}`, async ({ page }, info) => {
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
        "/api/auth/me": { id: "sample", name: "Sample operator" },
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
      let settle!: () => void;
      const sample = new Promise<void>(resolve => { settle = resolve; });
      const writes: string[] = [];
      await page.route("**/api/**", async r => {
        const path = new URL(r.request().url()).pathname;
        if (r.request().method() !== "GET" && !["/api/metrics/web-vitals", "/api/usage/page-view"].includes(path)) writes.push(path);
        if (path.startsWith("/api/runs")) await sample;
        return r.fulfill({ json: data[path] ?? {} });
      });
      await page.goto("/work/remediation", { waitUntil: "domcontentloaded" });
      if (mobile) await expect(page.locator(".remediation-mobile-loading")).toBeVisible();
      else await expect(page.getByText("Manual Dispatch", { exact: true })).toBeVisible();
      await page.screenshot({ path: info.outputPath("loading.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      if (!mobile) {
        await expect(page.getByText("Loading workflow runs…")).toBeVisible();
        await expect(page.getByText(/No failed runs/)).toHaveCount(0);
      }
      settle();
      if (mobile) await page.getByRole("button", { name: /Failed run: Build checks/ }).click();
      else await expect(page.getByText("Manual Dispatch", { exact: true })).toBeVisible();
      const fix = page.getByTestId("fix-failed-run");
      if (!mobile) {
        const agent = page.getByRole("combobox", { name: "Agent for this failed run" });
        await page.getByRole("button", { name: "Preview", exact: true }).focus();
        await page.keyboard.press("Shift+Tab");
        await expect(agent).toBeFocused();
        await expect(agent).toHaveCSS("outline-style", "solid");
        await expect(agent).toHaveCSS("outline-width", "2px");
        await expect(agent).toHaveCSS("outline-color",
          colorScheme === "light" ? "rgb(28, 28, 26)" : "rgb(236, 235, 231)");
      }
      await page.screenshot({ path: info.outputPath("runs.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      await expect(fix).toBeVisible({ timeout: 3000 });
      const action = mobile ? fix : page.getByRole("button", { name: "Preview", exact: true });
      await action.focus();
      await page.keyboard.press("Shift+Tab");
      await page.keyboard.press("Tab");
      await expect(action).toBeFocused();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      if (!mobile) {
        await expect(fix).toBeDisabled();
        await action.press("Enter");
        await expect(fix).toBeEnabled();
        await page.locator("#main-content").getByRole("button", { name: "Refresh", exact: true }).click();
        await expect(action).toBeEnabled();
        await expect(fix).toBeDisabled();
      }
      expect(writes).toEqual(mobile ? [] : ["/api/agent-remediation/plan"]);
    });
  }
}
