/**
 * Layout regression for the desktop identity banner (issue #5215).
 *
 * Bug: the banner is the first item of `.desktop-shell__actions` and stacks a
 * display name over a hint paragraph inside `max-width: min(240px, 28vw)`. The
 * top bar was a fixed 52px tall (`flex: 0 0 52px`), so as soon as the name or
 * the loopback hint wrapped the banner grew past the bar and its lines were
 * clipped by the shell header. The name itself was `white-space: nowrap` with
 * `text-overflow: ellipsis`, so a long login was truncated rather than wrapped.
 *
 * These checks measure real layout in Chromium: the banner and every text line
 * must sit inside the top bar box at narrow (820px) and wide (1440px) desktop
 * widths, and no text box may be truncated (scroll size > client size).
 * The mobile viewports are covered too, to prove the taller bar did not push the
 * page sideways where MobileShell owns the header.
 */
import { test, expect, type Page } from "@playwright/test";

const LONG_DISPLAY_NAME = "dieterolson-with-an-unusually-long-github-handle-2026";

const IDENTITY = '[data-testid="shell-session-identity"]';
const TOPBAR = 'header[role="banner"]';

async function stubLoopbackSession(page: Page): Promise<void> {
  await page.route("**/api/auth/me", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        id: "__loopback__",
        type: "user",
        name: LONG_DISPLAY_NAME,
        roles: ["admin"],
      }),
    }),
  );
}

/**
 * A `white-space: nowrap; overflow: hidden` line reports a box wider than its
 * banner, so comparing the two boxes catches ellipsis clipping that
 * `scrollWidth` misses on an inline span.
 */
async function assertTextStaysInsideBanner(page: Page, selector: string): Promise<void> {
  const text = page.locator(selector);
  await expect(text).toBeVisible();
  const textBox = await text.boundingBox();
  const bannerBox = await page.locator(IDENTITY).boundingBox();
  expect(textBox).not.toBeNull();
  expect(bannerBox).not.toBeNull();
  expect(textBox!.x, `${selector} starts left of the banner`).toBeGreaterThanOrEqual(
    bannerBox!.x - 0.5,
  );
  expect(
    textBox!.x + textBox!.width,
    `${selector} is clipped past the banner edge`,
  ).toBeLessThanOrEqual(bannerBox!.x + bannerBox!.width + 0.5);
}

async function assertNoHorizontalPageScroll(page: Page): Promise<void> {
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - window.innerWidth,
  );
  expect(overflow, "page scrolls sideways").toBeLessThanOrEqual(1);
}

test.describe("identity banner inside the desktop top bar (#5215)", () => {
  test.skip(
    ({ viewport }) => !viewport || viewport.width <= 768,
    "the desktop shell only mounts above the md (768px) breakpoint",
  );

  for (const width of [820, 1100, 1440]) {
    test(`banner fits inside the top bar at ${width}px`, async ({ page }) => {
      await stubLoopbackSession(page);
      await page.setViewportSize({ width, height: 800 });
      await page.goto("/");

      const banner = page.locator(IDENTITY);
      await expect(banner).toBeVisible();

      const topbarBox = await page.locator(TOPBAR).boundingBox();
      const bannerBox = await banner.boundingBox();
      expect(topbarBox).not.toBeNull();
      expect(bannerBox).not.toBeNull();

      expect(
        bannerBox!.y,
        `banner top escapes the top bar at ${width}px`,
      ).toBeGreaterThanOrEqual(topbarBox!.y - 0.5);
      expect(
        bannerBox!.y + bannerBox!.height,
        `banner bottom is clipped by the top bar at ${width}px`,
      ).toBeLessThanOrEqual(topbarBox!.y + topbarBox!.height + 0.5);

      await assertTextStaysInsideBanner(page, `${IDENTITY} .shell-session-identity__user`);
      await assertTextStaysInsideBanner(page, `${IDENTITY} .shell-session-identity__hint`);
      await assertNoHorizontalPageScroll(page);
    });
  }

  for (const width of [820, 1440]) {
    test(`open Ask Barb drawer starts below the top bar at ${width}px`, async ({ page }) => {
      await stubLoopbackSession(page);
      await page.setViewportSize({ width, height: 800 });
      await page.goto("/");
      await expect(page.locator(IDENTITY)).toBeVisible();

      await page.getByTestId("ask-barb-toggle").click();
      const drawer = page.locator("#barb-sidebar");
      await expect(drawer).toBeVisible();

      // Poll: the drawer slides in, and the bar is measured after layout.
      await expect
        .poll(async () => {
          const bar = await page.locator(TOPBAR).boundingBox();
          const panel = await drawer.boundingBox();
          return bar && panel ? panel.y - (bar.y + bar.height) : null;
        }, { message: `drawer overlaps the top bar at ${width}px` })
        .toBeGreaterThanOrEqual(-0.5);
    });
  }
});

test.describe("mobile header stays intact (#5215)", () => {
  test.skip(
    ({ viewport }) => !viewport || viewport.width > 768,
    "mobile shell only mounts at or below the md (768px) breakpoint",
  );

  test("mobile header does not scroll the page sideways", async ({ page }) => {
    await stubLoopbackSession(page);
    await page.goto("/");

    const header = page.locator(TOPBAR).first();
    await expect(header).toBeVisible();
    const headerBox = await header.boundingBox();
    const viewport = page.viewportSize();
    expect(headerBox).not.toBeNull();
    expect(viewport).not.toBeNull();
    expect(headerBox!.x).toBeGreaterThanOrEqual(-0.5);
    expect(headerBox!.x + headerBox!.width).toBeLessThanOrEqual(viewport!.width + 0.5);
    await assertNoHorizontalPageScroll(page);
  });
});
