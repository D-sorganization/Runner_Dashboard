import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ reducedMotion: "reduce", serviceWorkers: "block" });

for (const width of [390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Command ${width} ${colorScheme}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = overviewResponses("healthy");
      const board = { active: [{ rank: 1, item: "Check the review queue", project: "Sample" }],
        disagreements: [], deferred: [] };
      data["/api/coordination/host-lanes"] = { hosts: [
        { host: "Example", online: true, repos: [{ repo: "Build", lanes: [{ status: "Paused", session: "A" }] }] },
        { host: "Sample", stale: true, _sampled_at: "2026-01-01T11:46:00Z" },
      ] };
      const row = (repo: string, max: number) => ({
        repo, open_pr_age: { count: 2, p50_hours: 10, max_hours: max, over_rule_hours: Number(max > 48) },
        pr_cycle_time: { sample_size: 2, p50_hours: 30 }, weekly_issue_burn: { net: 2, opened: 3, closed: 5 },
      });
      const flow = { available: true, pr_age_rule_hours: 48, repos: [row("Build", 48), row("Web", 49)] };
      data["/api/v1/fleet/flow-metrics"] = flow;
      await page.route("**/api/**", r => r.fulfill({ json: data[new URL(r.request().url()).pathname] ??
        { available: true, board, meetings: [], proposals: [], directives: [] } }));
      await page.goto("/staff/fleet-command");
      await expect(page.getByTestId("flow-metrics-table")).toContainText("Web");
      const summary = page.getByRole("region", { name: "Command summary" });
      if (await summary.count()) await expect(summary).toContainText("Paused 1");
      await page.screenshot({ path: info.outputPath("command.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      await expect(summary).toContainText("Pending 4");
      await expect(summary).toContainText("Stale · last sample 14m ago");
      const status = summary.getByRole("status");
      await expect(status).toContainText("Attention 1");
      const checkPage = async () => {
        const { violations } = await new AxeBuilder({ page }).analyze();
        expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
          .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      };
      await checkPage();
      const dark = colorScheme === "dark";
      const pending = summary.getByText("Pending 4");
      await expect(pending).toHaveCSS("color", dark ? "rgb(22, 22, 21)" : "rgb(255, 255, 255)");
      await expect(pending).toHaveCSS("background-color", dark ? "rgb(255, 205, 90)" : "rgb(128, 80, 0)");
      await expect(summary.getByText("Open PRs").locator("..").locator("dd")).toHaveCSS("font-weight", "400");
      const changes = await status.evaluateHandle(el => {
        const list: string[] = [];
        new MutationObserver(() => list.push(el.textContent ?? "")).observe(el,
          { childList: true, subtree: true, characterData: true });
        return list;
      });
      const refresh = summary.getByRole("button", { name: "Refresh summary" });
      await refresh.focus();
      await page.keyboard.press("Tab");
      const review = summary.getByRole("link", { name: /Review Web/ });
      await expect(review).toBeFocused();
      await expect(review).toHaveCSS("outline-style", "solid");
      await refresh.click();
      await expect(refresh).toBeEnabled();
      expect(await changes.jsonValue()).toEqual([]);
      await summary.getByRole("link", { name: /Review Web/ }).click();
      await expect(page.getByTestId("flow-metrics-row-Web")).toBeFocused();
      if (width === 390) {
        const row = page.getByTestId("flow-metrics-row-Web");
        const badgeCell = row.locator("td").nth(2);
        expect(await badgeCell.evaluate(cell => getComputedStyle(cell, "::before").content)).toContain(">48h");
        await row.screenshot({ path: info.outputPath("flow-row.png") });
      }
      flow.repos[1] = row("Web", 48);
      await refresh.click();
      await expect(status).toContainText("Attention 0");
      expect(await changes.jsonValue()).toHaveLength(1);
      await expect(summary.getByText("Pending 4")).toHaveCSS("background-color",
        colorScheme === "light" ? "rgb(233, 231, 226)" : "rgb(42, 41, 38)");
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      await checkPage();
    });
  }
}
