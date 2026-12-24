import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ reducedMotion: "reduce", serviceWorkers: "block" });
for (const width of [390, 1180, 1280, 1366, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Context ${width} ${colorScheme}`, async ({ page }, info) => {
      const phone = width === 390;
      const laptop = width === 1366;
      await page.setViewportSize({ width, height: phone ? 844 : laptop ? 728 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = overviewResponses("healthy");
      const thread = { id: "review", title: "Build review", participants: ["barb"], kind: "auto", status: "active" };
      const role = { name: "barb", title: "Coordinator", group: "leadership", valid: true, summary: "Review build results" };
      const base = "/api/v1/staff";
      data[base + "/barb/status"] = { role: "primary", degraded: laptop, fenced: false };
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
      const details = drawer.getByRole("group", { name: "Context details" });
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
      if (width <= 1280) {
        await expect(page.locator("body")).toHaveCSS("overflow", "hidden");
        await expect.soft(drawer).toHaveAttribute("aria-modal", "true", { timeout: 1500 });
        await expect.soft(drawer).toHaveRole("dialog", { timeout: 1500 });
        expect(await trigger.evaluate(el => !!el.closest("[inert]"))).toBe(true);
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      if (width <= 1280) {
        await drawer.locator(phone ? ".staff-mobile__drawer-header h2" : ".context-role-title").click();
        await page.keyboard.press("Control+k");
        await expect(page.getByRole("dialog", { name: "Command palette" })).toHaveCount(0);
        await page.keyboard.press("?");
        await expect(page.locator('[role="dialog"]')).toHaveCount(1);
        await expect(phone ? drawer : details).toBeFocused();
        if (!phone) await drawer.focus();
        await page.keyboard.press("Shift+Tab");
        expect(await drawer.evaluate(el => el !== document.activeElement && el.contains(document.activeElement))).toBe(true);
        await page.keyboard.press("Tab");
        await expect(close).toBeFocused();
      }
      if (!phone && width <= 1280) {
        // The sticky reconnect banner must paint below the role details.
        await expect(page.locator(".thread-reconnecting-banner")).toBeVisible();
        await expect(page.locator(".staff-console__main")).toHaveCSS("isolation", "isolate");
        const railState = () => page.evaluate(() => localStorage.getItem("dashboard.sidebar.railCollapsed"));
        const before = await railState();
        await page.keyboard.press("[");
        expect.soft(await railState()).toEqual(before);
        await page.keyboard.press("Control+k");
        await expect(page.getByRole("dialog", { name: "Command palette" })).toHaveCount(0);
        await page.keyboard.press("?");
        await expect(close).toBeFocused();
      }
      if (laptop) {
        // The short laptop layout (#5299) must fit the composer alongside the open pane.
        await expect(drawer).toHaveRole("complementary");
        await expect(close).toBeInViewport({ ratio: 1 });
        const composer = page.getByRole("region", { name: "Message composer" });
        await expect(composer).toBeInViewport({ ratio: 1 });
        const box = (await composer.boundingBox())!;
        expect(box.y + box.height).toBeLessThanOrEqual((await page.locator(".staff__activity").boundingBox())!.y);
        expect(box.x + box.width).toBeLessThanOrEqual((await drawer.boundingBox())!.x);
        await drawer.getByRole("tab", { name: "Projects" }).focus();
        await page.keyboard.press("Tab");
        await expect(details).toBeFocused();
        await page.keyboard.press("End");
        await expect.poll(() => details.evaluate(el => el.scrollTop)).toBeGreaterThan(0);
        const input = composer.locator("textarea");
        await input.focus();
        await expect(input).toBeFocused();
        await page.keyboard.press("Escape");
        await expect(drawer).toBeVisible();
        await close.focus();
      }
      if (width === 1440) {
        await expect(drawer).toHaveRole("complementary");
        await page.setViewportSize({ width: 1180, height: 900 });
        await expect(drawer).toHaveRole("dialog");
        await expect(page.locator("body")).toHaveCSS("overflow", "hidden");
        await page.setViewportSize({ width, height: 900 });
        await expect(drawer).toHaveRole("complementary");
        await expect(drawer).not.toHaveAttribute("aria-modal", "true");
        expect(await trigger.evaluate(el => !!el.closest("[inert]"))).toBe(false);
        await expect(close).toBeFocused();
      }
      await page.keyboard.press("Escape");
      await expect(drawer).toBeHidden();
      await expect(trigger).toBeFocused();
      // Exercise the shortcut after dismissal on shells with the collapsible rail.
      if (!phone && width <= 1280 && await page.getByRole("button", { name: "Collapse sidebar" }).isVisible()) {
        await page.keyboard.press("[");
        await expect(page.getByRole("button", { name: "Expand sidebar" })).toBeFocused();
      }
    });
  }
}
