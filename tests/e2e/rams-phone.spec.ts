import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ hasTouch: true, reducedMotion: "reduce", serviceWorkers: "block" });

for (const colorScheme of ["light", "dark"] as const) {
  for (const width of [390, 1180, 1280, 1440]) {
    test(`Telemetry ${width} ${colorScheme}`, async ({ page }, info) => {
      const phone = width === 390;
      await page.setViewportSize({ width, height: phone ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = overviewResponses("healthy");
      data["/api/fleet/nodes"] = { nodes: [
        { name: "Sample", online: true, system: { cpu: { percent: 0 }, memory: { percent: 44 }, uptime_seconds: 0 } },
        { name: "Unmeasured", online: true, system: {} },
      ] };
      await page.route("**/api/**", r => r.fulfill({ json: data[new URL(r.request().url()).pathname] ?? {} }));
      await page.goto("/fleet");
      await expect(page.getByRole("region", { name: "Fleet Capacity", exact: true })).toContainText("Sample");
      const shot = (name: string) => page.screenshot({ path: info.outputPath(name + ".png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      await shot("fleet");
      if (phone) {
        for (const button of await page.locator(".fleet-mobile button").all()) {
          const box = await button.boundingBox();
          expect(Math.min(box!.height, box!.width)).toBeGreaterThanOrEqual(44);
        }
        const filters = page.getByRole("group", { name: "Filter by status" });
        const first = filters.getByRole("button").first();
        await first.focus();
        await page.keyboard.press("Tab");
        await expect(filters.getByRole("button").nth(1)).toHaveCSS("outline-style", "solid");
        expect(await filters.evaluate(el => el.scrollWidth - el.clientWidth)).toBe(0);
        const tip = page.getByRole("tooltip");
        const trigger = page.getByRole("button", { name: "GPU details" }).first();
        await trigger.tap();
        await expect(tip).toBeVisible();
        await trigger.tap();
        await expect(tip).toBeHidden();
        await trigger.tap();
        await expect(tip).toBeVisible();
        await expect(tip).toHaveCSS("background-color", colorScheme === "dark" ? "rgb(35, 34, 32)" : "rgb(252, 251, 249)");
        await expect(tip).toBeInViewport({ ratio: 1 });
        await shot("details");
        await page.keyboard.press("Escape");
        await expect(tip).toBeHidden();
        await trigger.tap();
        await page.getByRole("heading", { name: "Sample", exact: true }).first().tap({ timeout: 5000 });
        await expect(tip).toBeHidden();
        const cli = page.getByRole("button", { name: "CLI sessions details" }).first();
        await cli.focus();
        await page.keyboard.press("Enter");
        await expect(tip).toBeVisible();
        await page.keyboard.press("Escape");
        await expect(tip).toBeHidden();
        await page.keyboard.press("Tab");
        await expect(tip).toBeHidden();
        await expect(page.getByRole("article", { name: /Runner Unmeasured/ })).toContainText("Uptime unknown");
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
    });
  }

  test(`Command rows ${colorScheme}`, async ({ page }, info) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
    const active = [{ rank: 1, item: "Review capacity", project: "Sample", assigned_to: "Team", tracking: "#42" }];
    const board = { active, disagreements: [], deferred: [] };
    await page.route("**/api/**", r => r.fulfill({ json: {
      available: true, board, meetings: [], proposals: [], directives: [], repos: [], sessions: [],
    } }));
    await page.goto("/staff/fleet-command");
    const table = page.getByTestId("priorities-active");
    await expect(table).toContainText("Review capacity");
    await page.screenshot({ path: info.outputPath("cards.png"), animations: "disabled" });
    await expect(table.getByRole("columnheader")).toHaveCount(5);
    const row = table.locator("tbody tr");
    await expect(row.getByRole("cell")).toHaveCount(5);
    expect(await row.locator("td").evaluateAll(cells => cells.map(c => c.getAttribute("data-field"))))
      .toEqual(await table.getByRole("columnheader").allTextContents());
    const tabs = page.getByRole("tablist", { name: "Fleet Command sections" });
    expect(await tabs.evaluate(el => el.scrollWidth - el.clientWidth)).toBe(0);
    for (const item of await page.locator(".fleet-cmd :is(button, a, select):visible").all()) {
      const box = await item.boundingBox();
      expect(Math.min(box!.height, box!.width)).toBeGreaterThanOrEqual(44);
    }
    await expect(row).toHaveCSS("display", "grid");
    expect(await table.evaluate(t => t.scrollWidth)).toBeLessThanOrEqual(390);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
    const { violations } = await new AxeBuilder({ page }).analyze();
    expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
      .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
  });
}
