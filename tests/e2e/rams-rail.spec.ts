import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

// The SPA registers a service worker (frontend/src/main.tsx) and a worker-served
// /api response bypasses page.route, so the mocks below never apply (#5244).
test.use({ serviceWorkers: "block" });

for (const width of [1440, 1280, 1180, 390]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Navigation ${width} ${colorScheme}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = overviewResponses("pending");
      await page.route("**/api/**", r => r.fulfill({ json: data[new URL(r.request().url()).pathname] ?? {} }));
      await page.goto("/fleet");
      await expect(page.locator(width === 390 ? ".fleet-mobile" : ".overview-page")).toContainText(
        width === 390 ? "Sample" : "Example lane");
      const rail = page.getByRole("navigation", { name: "Dashboard sections" });
      const shot = async (name: string) => {
        await page.screenshot({ path: info.outputPath(name + ".png"), animations: "disabled",
          mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
        const { violations } = await new AxeBuilder({ page }).analyze();
        expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
          .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      };
      await shot("expanded");
      if (width === 390) return expect(rail).toHaveCount(0);
      await expect(rail).toHaveCSS("width", width < 1280 ? "204px" : "224px");
      const queue = rail.getByRole("button", { name: "Queue", exact: true });
      await expect(queue).toHaveAccessibleDescription("2 queued");
      await queue.focus();
      await page.keyboard.press("[");
      await expect(rail).toHaveCSS("width", "44px");
      await expect(rail.getByRole("button", { name: "Expand sidebar" })).toBeFocused();
      await expect(rail.locator(":focus-visible")).toHaveCSS("outline-style", "solid");
      await shot("collapsed");
      await queue.click();
      await expect(page).toHaveURL(/\/work$/);
      await page.reload();
      await expect(rail).toHaveCSS("width", "44px");
      await page.keyboard.press("[");
      await expect(rail.getByRole("button", { name: "Collapse sidebar" })).toBeFocused();
    });
  }
}

test("Kanban auto-tuck, blocked storage and deep queues", async ({ page }) => {
  await page.setViewportSize({ width: 1180, height: 900 });
  await page.addInitScript(() => Object.defineProperty(Storage.prototype, "setItem",
    { value: () => { throw new DOMException("Storage denied", "SecurityError"); } }));
  await page.route("**/api/**", r => r.fulfill({ json: { queued: 12345 } }));
  await page.goto("/work/kanban");
  const rail = page.getByRole("navigation", { name: "Dashboard sections" });
  await expect(rail).toHaveCSS("width", "44px");
  const queue = rail.getByRole("button", { name: "Queue", exact: true });
  await expect(queue).toHaveAccessibleDescription("12345 queued");
  await expect(queue).toHaveAttribute("data-depth", "99+");
  await rail.getByRole("button", { name: "Expand sidebar" }).click();
  await expect(queue).toHaveAttribute("data-depth", "12345");
  await expect(rail).toHaveCSS("width", "204px");
});
