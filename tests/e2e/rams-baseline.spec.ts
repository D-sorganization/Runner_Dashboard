import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

const cases = {
  healthy: "Fleet Operational",
  pending: "Queued2",
  paused: "Paused",
  stale: "Stale",
  breach: "Success rate: 30%",
} as const;

const scenarios = Object.keys(cases) as Array<keyof typeof cases>;

for (const width of [1440, 1280, 1180, 390]) {
  const mobile = width === 390;
  test.describe(`Rams Overview ${width}`, () => {
    test.use({
      viewport: { width, height: width === 390 ? 844 : 900 },
      reducedMotion: "reduce",
      serviceWorkers: "block",
    });

    for (const scenario of [...scenarios, "dark"] as const) {
      test(scenario, async ({ page }, info) => {
        const state = scenario === "dark" ? "healthy" : scenario;
        const colorScheme = scenario === "dark" ? "dark" : "light";
        await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
        await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
        const data = overviewResponses(state);
        await page.route("**/api/**", (route) =>
          route.fulfill({
            json: data[new URL(route.request().url()).pathname] ?? {},
          }),
        );
        await page.goto("/fleet");
        await expect(page.locator("html")).toHaveAttribute(
          "data-theme",
          colorScheme,
        );
        const canvas = colorScheme === "light" ? "#f3f2ef" : "#161615";
        const root = page.locator("html");
        await expect(root).toHaveCSS("--bg", canvas);
        await expect(root).toHaveCSS("--bg-primary", canvas);
        await expect(root).toHaveCSS("font-variant-numeric", "tabular-nums");
        await expect(page.locator("body")).toHaveCSS("transition-duration", "0s");
        const selector = mobile ? ".fleet-mobile" : ".overview-page";
        const overview = page.locator(selector);
        if (mobile) {
          await expect(overview).toContainText("Sample");
          await expect(overview).toContainText(
            state === "stale" ? /stale/i : state === "breach" ? "95%" : "23%",
          );
        } else {
          await expect(overview).toContainText("Example lane");
          await expect(overview).toContainText(cases[state]);
        }
        await page.screenshot({
          path: info.outputPath("overview.png"),
          animations: "disabled",
          mask: [page.getByTestId("sidebar-footer")],
          maskColor: "#888888",
        });
        await info.attach("overview.png", {
          path: info.outputPath("overview.png"),
          contentType: "image/png",
        });
        expect(
          await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(width);
        const { violations } = await new AxeBuilder({ page })
          .analyze();
        const blocking = violations.filter(
          (v) => v.impact === "critical" || v.impact === "serious",
        );
        expect(
          blocking.map((v) => [v.id, v.nodes.map((n) => n.target)]),
        ).toEqual([]);
        if (state === "healthy") {
          // Tab from the first control to the next real link or filter.
          await overview.getByRole("button").first().focus();
          await page.keyboard.press("Tab");
          const focus = overview.locator(":focus-visible");
          await expect(focus).toHaveCSS("outline-style", "solid");
          await expect(focus).not.toHaveCSS("outline-width", "0px");
        }
        if (!mobile && scenario === "healthy") {
          // The retry action appears when freshness expires. Its sibling must stay put.
          const deployment = overview.getByRole("button", { name: "Deployment state" });
          const retry = overview.getByRole("button", { name: "Retry Check" });
          await expect(retry).toBeHidden();
          await expect(deployment).toBeVisible();
          const before = await deployment.boundingBox();
          await page.clock.setFixedTime(new Date("2026-01-01T12:01:00Z"));
          await expect(retry).toBeVisible({ timeout: 15_000 });
          await expect(overview).toContainText("Fleet Stale");
          expect(await deployment.boundingBox()).toEqual(before);
        }
      });
    }
  });
}
