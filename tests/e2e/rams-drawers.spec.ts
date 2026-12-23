import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ reducedMotion: "reduce", serviceWorkers: "block" });
for (const width of [390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Context ${width} ${colorScheme}`, async ({ page }, info) => {
      const phone = width === 390;
      await page.setViewportSize({ width, height: phone ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = overviewResponses("healthy");
      const thread = { id: "review", title: "Build review", participants: ["barb"], kind: "auto", status: "active" };
      const role = { name: "barb", title: "Coordinator", group: "leadership", valid: true, summary: "Review build results" };
      const base = "/api/v1/staff";
      data[base + "/roster"] = { roles: [role] };
      data[base + "/board"] = { machine: "Example", running: [], queued: [], recent: [] };
      data["/api/staff/quota"] = { providers: [] };
      data["/api/staff/usage/snapshot"] = { providers: [], snapshot_stale: false };
      data[base + "/inbox"] = { count: 0, unread_count: 0, items: [], sources: {} };
      data[base + "/threads"] = { threads: [thread] };
      data[base + "/threads/review"] = { thread, messages: [] };
      await page.route("**/api/**", r => {
        const path = new URL(r.request().url()).pathname;
        return path.endsWith("/stream") ? r.fulfill({ status: 204 }) : r.fulfill({
          json: data[path] ?? { roles: [], messages: [], runs: [], items: [], threads: [], entries: [] },
        });
      });
      await page.goto("/staff?thread=review");
      const trigger = phone ? page.getByTestId("staff-mobile-details-btn") : page.locator(".staff-console__context-toggle");
      await expect(trigger).toBeVisible({ timeout: 20000 });
      if (await trigger.getAttribute("aria-expanded") === "true") await trigger.click();
      await trigger.focus({ timeout: 8000 });
      await page.keyboard.press("Enter");
      const drawer = phone ? page.getByTestId("staff-mobile-context-drawer") : page.locator(".staff-console__context");
      await expect(drawer).toBeVisible();
      const close = drawer.getByRole("button", { name: /close (details|role context)/i });
      await page.screenshot({ path: info.outputPath("context.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      await expect(close).toBeFocused({ timeout: 1500 });
      await expect(close).toHaveCSS("outline-style", "solid");
      expect((await close.boundingBox())!.height).toBeGreaterThanOrEqual(44);
      if (width <= 1280) {
        await page.keyboard.press("Shift+Tab");
        expect(await drawer.evaluate(el => el.contains(document.activeElement))).toBe(true);
        await page.keyboard.press("Tab");
        await expect(close).toBeFocused();
      }
      if (phone) await expect(page.locator("body")).toHaveCSS("overflow", "hidden");
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      await page.keyboard.press("Escape");
      await expect(drawer).toBeHidden();
      await expect(trigger).toBeFocused();
    });
  }
}
