import { test, expect } from "@playwright/test";
import { overviewResponses } from "./fakes/rams";

// A service worker would serve /api requests itself and bypass page.route.
test.use({ serviceWorkers: "block" });

for (const width of [390, 760, 761, 1280]) {
  test(`machine inventory at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
    const data = overviewResponses("healthy");
    await page.route("**/api/**", (route) =>
      route.fulfill({
        json: data[new URL(route.request().url()).pathname] ?? {},
      }),
    );
    await page.goto("/fleet#machines");
    const table = page.getByRole("table", { name: "Machine inventory" });
    const button = page.getByRole("button", {
      name: "expand Sample telemetry",
    });
    await expect(button).toBeVisible();
    const row = table.getByRole("row").filter({ has: button });
    await expect(row).toHaveCSS("display", width <= 760 ? "grid" : "table-row");
    await button.focus();
    await page.keyboard.press("Enter");
    await expect(button).toHaveAttribute("aria-expanded", "true");
    await expect(table).toContainText("OS & System Details");
    expect(
      await table.evaluate((el) => el.getBoundingClientRect().right),
    ).toBeLessThanOrEqual(width);
    const actions = table.getByRole("button", { name: /Actions for machine/ });
    await actions.click();
    await expect(
      page.getByRole("menuitem", { name: "Diagnose" }),
    ).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(actions).toBeFocused();
    if (width <= 760) {
      for (const control of await row.getByRole("button").all()) {
        const box = await control.boundingBox();
        expect(Math.min(box!.width, box!.height)).toBeGreaterThanOrEqual(44);
      }
      await page.getByRole("link", { name: "Fleet overview" }).click();
      await expect(page.locator(".fleet-mobile")).toBeVisible();
      await page.getByRole("link", { name: "Machine inventory" }).click();
      await expect(button).toBeVisible();
    }
  });
}
