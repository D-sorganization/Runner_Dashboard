import { expect, test, type Page } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

const custom = { id: "reading", name: "Reading", isDark: false, createdAt: "2026-01-01",
  cssVars: { "--bg-primary": "#fffdf4", "--reading-size": "16px" } };
test.use({ serviceWorkers: "block", reducedMotion: "reduce" });
test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
  const fixture: Record<string, unknown> = {
    "/api/events": { events: [] },
    "/api/runners": [{ id: 1, name: "Example", status: "online", busy: false }],
    "/api/stats": { queued: 0, runs_completed: 10, success_rate: 100 },
    "/api/fleet/nodes": { nodes: [{ name: "Sample", online: true,
      system: { timestamp: "2026-01-01T11:59:55Z", cpu: { percent: 23 }, memory: { percent: 45 } } }] },
    "/api/coordination/host-lanes": { hosts: [{ host: "Sample", online: true, repos: [] }] },
  };
  await page.route("**/api/**", r => r.fulfill({ json: fixture[new URL(r.request().url()).pathname] ?? {} }));
});

async function holdReact(page: Page) {
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  await page.route(/\/(assets\/index-[^/]+\.js|src\/main\.tsx)(\?.*)?$/, async r => {
    await hold;
    await r.continue();
  });
  return release;
}

test("Auto follows the system during startup, then yields to React", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "light" });
  const release = await holdReact(page);
  const chrome = page.locator('meta[name="theme-color"]');
  await page.goto("/fleet", { waitUntil: "commit" });
  try {
    await expect(page.locator("#root")).toBeEmpty();
    await expect(chrome).toHaveAttribute("content", "#f3f2ef");
    await page.emulateMedia({ colorScheme: "dark" });
    await expect(chrome).toHaveAttribute("content", "#161615");
    await expect(page.locator("html")).toHaveCSS("--bg-primary", "#161615");
    await page.evaluate(() => localStorage.setItem("runner-dashboard:theme-mode", "nord"));
  } finally { release(); }
  await expect(chrome).toHaveAttribute("content", "#2e3440");
  await page.emulateMedia({ colorScheme: "light" });
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(chrome).toHaveAttribute("content", "#2e3440");
});

for (const width of [1440, 1280, 1180, 390]) {
  for (const scheme of ["light", "dark"] as const) {
    test(`Saved ${scheme} before React at ${width}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      const expected = scheme === "light" ? "#f3f2ef" : "#161615";
      await page.emulateMedia({ colorScheme: scheme === "light" ? "dark" : "light", reducedMotion: "reduce" });
      await page.addInitScript(mode => localStorage.setItem("runner-dashboard:theme-mode", mode), scheme);
      const release = await holdReact(page);
      const read = () => page.evaluate(() => ({
        theme: document.documentElement.dataset.theme,
        chrome: document.querySelector('meta[name="theme-color"]')?.getAttribute("content"),
        canvas: getComputedStyle(document.documentElement).getPropertyValue("--bg-primary").trim(),
      }));
      await page.goto("/fleet", { waitUntil: "commit" });
      let before;
      try {
        await page.locator("#root").waitFor({ state: "attached" });
        await expect(page.locator("#root")).toBeEmpty();
        before = await read();
        await page.screenshot({ path: info.outputPath("startup.png") });
      } finally { release(); }
      const area = page.locator(width === 390 ? ".fleet-mobile" : ".overview-page");
      await expect(area).toContainText(width === 390 ? "Sample" : "Fleet Operational");
      await expect(page.getByText(/tab encountered an error/)).toHaveCount(0);
      await page.screenshot({ path: info.outputPath("page.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      expect(before).toEqual({ theme: scheme, chrome: expected, canvas: expected });
      expect(await read()).toEqual(before);
      await area.getByRole("button").first().focus();
      await page.keyboard.press("Tab");
      await expect(area.locator(":focus-visible")).toHaveCSS("outline-style", "solid");
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
    });
  }
}

test("saved custom palette survives offline startup and a reload", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.addInitScript(theme => {
    localStorage.setItem("runner-dashboard:theme-mode", theme.id);
    localStorage.setItem("runner-dashboard:custom-themes", JSON.stringify([theme]));
  }, custom);
  await page.goto("/offline.html");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute("content", "#fffdf4");
  await page.goto("/fleet");
  await expect(page.locator(".overview-page, .fleet-mobile").first()).toBeVisible();
  await expect(page.locator("html")).toHaveCSS("--bg-primary", "#fffdf4");
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute("content", "#fffdf4");
});

for (const mode of ["system", "unavailable", "nord"]) {
  test(`Chrome follows ${mode} preferences`, async ({ page }) => {
    await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
    await page.addInitScript(pref => {
      if (pref === "unavailable") {
        Object.defineProperty(window, "localStorage", { get() { throw new Error("Storage denied"); } });
      } else localStorage.setItem("runner-dashboard:theme-mode", pref);
    }, mode);
    await page.goto("/fleet");
    await expect(page.locator(".overview-page, .fleet-mobile").first()).toContainText("Sample");
    const meta = page.locator('meta[name="theme-color"]');
    await expect(meta).toHaveAttribute("content", mode === "nord" ? "#2e3440" : "#f3f2ef");
    await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
    await expect(meta).toHaveAttribute("content", mode === "nord" ? "#2e3440" : "#161615");
    await expect(page.locator("html")).toHaveCSS("color-scheme", "dark");
    await expect(page.locator("body")).toHaveCSS("transition-duration", "0s");
  });
}
