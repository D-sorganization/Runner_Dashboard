import { expect, test } from "@playwright/test";
import { overviewResponses } from "./fakes/rams";

// The PWA worker would otherwise answer requests before page.route can fake them.
test.use({ serviceWorkers: "block" });

test("phone bar keeps actions clear of Fleet and locks the drawer background", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const data = overviewResponses("healthy");
  await page.route("**/api/**", route =>
    route.fulfill({ json: data[new URL(route.request().url()).pathname] ?? {} }),
  );
  await page.goto("/fleet");
  const content = page.getByRole("main");
  await expect(content).toContainText("Sample");
  const bar = page.getByRole("banner");
  await expect(bar).toHaveCSS("height", "56px");
  const ask = bar.getByRole("button", { name: "Ask", exact: true });
  await expect(ask).toBeVisible();
  for (const button of await bar.getByRole("button").or(bar.getByRole("tab")).all()) {
    const box = await button.boundingBox();
    expect(box!.width).toBeGreaterThanOrEqual(44);
    expect(box!.height).toBeGreaterThanOrEqual(44);
    expect(box!.x + box!.width).toBeLessThanOrEqual(390);
  }
  const more = bar.getByRole("tab", { name: "More" });
  await more.click();
  const close = page.getByRole("button", { name: "Close drawer" });
  await expect(close).toBeFocused();
  await expect(page.locator("#main-content")).toHaveCSS("overflow", "hidden");
  await page.keyboard.press("Shift+Tab");
  await expect(page.getByRole("dialog").getByRole("button").last()).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(close).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(more).toBeFocused();
  await expect(content).toHaveCSS("overflow", "auto");
  await ask.click();
  await expect(page.getByRole("dialog", { name: /ask/i })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(ask).toBeFocused();
  await bar.getByRole("tab", { name: "Work" }).click();
  await expect(page).toHaveURL(/\/work\/?$/);
});
