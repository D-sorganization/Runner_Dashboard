/**
 * Clipping regressions on a 1366x728 laptop window (issue #5296).
 *
 * Every check measures real layout in Chromium against mocked API responses:
 *  1. the loopback identity banner takes one line per text and clears both edges
 *     of the top bar;
 *  2. the Staff Console composer is fully visible above "Activity and approvals";
 *  3. a persistent toast sits outside the scrolling page and the Barb drawer;
 *  4. every expanded sidebar entry sits above the sidebar footer.
 */
import { expect, test, type Locator, type Page } from "@playwright/test";

const VIEWPORT = { width: 1366, height: 728 };
const TOPBAR = 'header[role="banner"]';
const IDENTITY = '[data-testid="shell-session-identity"]';

test.use({ serviceWorkers: "block", viewport: VIEWPORT });

test.skip(({ isMobile }) => isMobile, "covers the desktop shell only");

const THREAD = {
  id: "thr_1", title: "Barb", kind: "direct", participants: ["user:me", "barb"], status: "active",
};
const ROSTER = {
  roles: [{ name: "barb", title: "Barb", summary: "Orchestrator", dispatchable: true, providers: ["claude_code_cli"] }],
  providers: { claude_code_cli: true },
};
const RESPONSES: Record<string, unknown> = {
  "/api/auth/me": { id: "__loopback__", type: "user", name: "Loopback development admin", roles: ["admin"] },
  "/api/v1/staff": ROSTER,
  "/api/v1/staff/roster": ROSTER,
  // The degraded banner is the tallest header stack the console has to share the window with.
  "/api/v1/staff/barb/status": { role: "primary", degraded: true, fenced: false },
  "/api/v1/staff/threads": { threads: [THREAD] },
  "/api/v1/staff/threads/thr_1": { thread: THREAD, messages: [] },
};

async function open(page: Page, path: string): Promise<void> {
  await page.route(
    (url) => url.pathname.startsWith("/api/"),
    (route) => {
      const body = RESPONSES[new URL(route.request().url()).pathname];
      return body
        ? route.fulfill({ json: body })
        : route.fulfill({ status: 503, json: { detail: "not mocked" } });
    },
  );
  await page.goto(path);
  await expect(page.locator(IDENTITY)).toBeVisible();
}

async function edges(locator: Locator): Promise<{ top: number; bottom: number; right: number }> {
  await expect(locator).toBeVisible();
  const box = await locator.boundingBox();
  if (!box) throw new Error("element has no layout box");
  return { top: box.y, bottom: box.y + box.height, right: box.x + box.width };
}

async function showUpdateToast(page: Page): Promise<Locator> {
  await page.evaluate(() => {
    const { __toaster } = window as unknown as {
      __toaster: { showToast: (message: string, options: object) => number };
    };
    __toaster.showToast("A dashboard update is ready.", {
      title: "New version", durationMs: 0, actionLabel: "Reload", onAction: () => undefined,
    });
  });
  const toast = page.locator(".toaster-toast");
  await expect(toast).toBeVisible();
  return toast;
}

test("loopback identity banner fits the top bar without wrapping", async ({ page }) => {
  await open(page, "/staff/fleet-command");
  const bar = await edges(page.locator(TOPBAR));
  const banner = await edges(page.locator(IDENTITY));
  expect(banner.top, "banner touches the window's top edge").toBeGreaterThanOrEqual(bar.top + 4);
  expect(banner.bottom, "banner touches the bar's bottom edge").toBeLessThanOrEqual(bar.bottom - 4);
  for (const part of ["user", "hint"]) {
    const lines = await page.locator(`.shell-session-identity__${part}`).evaluate((el) => {
      const range = document.createRange();
      range.selectNodeContents(el);
      return new Set([...range.getClientRects()].map((rect) => Math.round(rect.top))).size;
    });
    expect(lines, `${part} line count`).toBe(1);
  }
});

for (const [state, path] of [["home", "/staff"], ["thread", "/staff?thread=thr_1"]] as const) {
  for (const withToast of [false, true]) {
    test(`Staff ${state} composer stays above Activity${withToast ? " beside a toast" : ""}`, async ({ page }) => {
      await open(page, path);
      if (state === "thread") await expect(page.locator(".staff-console__thread")).toBeVisible();
      if (withToast) await showUpdateToast(page);
      const composer = page.getByRole("region", { name: "Message composer" });
      await expect(composer).toBeVisible();
      await expect(page.getByRole("button", { name: "Start UpstreamDrift" })).toBeAttached();
      const panel = await edges(page.locator(".staff-console__main"));
      const activity = await edges(page.locator(".staff__activity"));
      await expect
        .poll(async () => (await edges(composer)).bottom, { message: "composer is cut off by its panel" })
        .toBeLessThanOrEqual(panel.bottom + 0.5);
      expect((await edges(composer)).bottom).toBeLessThanOrEqual(activity.top);
      expect(activity.bottom).toBeLessThanOrEqual(VIEWPORT.height);
    });
  }
}

test("persistent update toast never covers the page or the Barb drawer", async ({ page }) => {
  await open(page, "/staff/fleet-command");
  const main = page.locator("#main-content");
  const before = await edges(main);
  const toast = await showUpdateToast(page);
  await expect
    .poll(async () => (await edges(toast)).top - (await edges(main)).bottom, { message: "toast overlaps the page" })
    .toBeGreaterThanOrEqual(0);

  await page.getByTestId("ask-barb-toggle").click();
  const drawer = page.locator("#barb-sidebar");
  // The lazy drawer replaces its loading placeholder, so a measurement can land mid-swap.
  await expect(async () => {
    const gap = (await edges(toast)).top - (await edges(drawer)).bottom;
    expect(gap, "toast overlaps the drawer").toBeGreaterThanOrEqual(0);
  }).toPass({ timeout: 10_000 });

  await page.getByRole("button", { name: "Dismiss notification" }).click();
  await expect.poll(async () => (await edges(main)).bottom).toBe(before.bottom);
});

test("every expanded sidebar entry sits above the footer", async ({ page }) => {
  await open(page, "/staff/fleet-command");
  const footer = await edges(page.getByTestId("sidebar-footer"));
  const rail = page.getByRole("navigation", { name: "Dashboard sections" });
  await expect(rail.locator('button[aria-expanded="false"]')).toHaveCount(0);
  const entries = await rail.locator("[data-nav-item]").all();
  expect(entries.length).toBeGreaterThan(10);
  for (const entry of entries) {
    const name = await entry.getAttribute("aria-label");
    const { top, bottom } = await edges(entry);
    expect(bottom, `${name} is clipped by the footer`).toBeLessThanOrEqual(footer.top);
    expect(bottom - top, `${name} keeps a 24px target`).toBeGreaterThanOrEqual(24);
  }
});
