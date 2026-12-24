import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

function settingsResponses() {
  const data = overviewResponses("healthy");
  const global = { preference: "rd-first", hosts: { rd: { enabled: true }, grokbot: { enabled: false } } };
  Object.assign(data, {
    "/api/staff/host-settings": { settings: { schema_version: 1, global, roles: {} }, resolved: [], path: "" },
    "/api/linear/workspaces": { workspaces: [] }, "/api/local-apps": { apps: [] },
    "/api/admin/principals": { principals: [] }, "/api/admin/tokens": { tokens: [] },
    "/api/push/subscriptions": { subscriptions: [] },
  });
  return data;
}

test.use({ reducedMotion: "reduce", serviceWorkers: "block" });
for (const width of [390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Settings ${width} ${colorScheme}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = settingsResponses();
      await page.route("**/api/**", r => {
        const path = new URL(r.request().url()).pathname;
        return r.fulfill({ status: path === "/api/push/vapid-public-key" ? 503 : 200, json: data[path] ?? {} });
      });
      await page.goto("/settings#theme");
      const theme = page.getByRole("region", { name: "Theme", exact: true });
      await expect(page.getByTestId("host-settings-panel")).toBeAttached({ timeout: 15000 });
      await expect(page.getByText("Push notifications not configured by operator")).toBeAttached();
      await theme.evaluate(el => el.scrollIntoView({ behavior: "instant", block: "start" }));
      await page.screenshot({ path: info.outputPath("preferences.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer"), page.locator("#linear-setup")], maskColor: "#888888" });
      const auto = theme.getByRole("button", { name: "Auto", exact: true });
      await expect(auto).toHaveAttribute("aria-pressed", "true", { timeout: 2000 });
      await expect(theme.getByRole("region", { name: "Fleet thresholds" })).toContainText("120 s");
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      const opposite = colorScheme === "light" ? "dark" : "light";
      const choice = theme.getByRole("button", { name: opposite === "dark" ? "Graphite" : "Warm Stone", exact: true });
      await choice.press("Enter");
      await expect(choice).toHaveCSS("outline-style", "solid");
      await expect(page.locator("html")).toHaveAttribute("data-theme", opposite);
      await page.reload();
      await expect(choice).toHaveAttribute("aria-pressed", "true");
      await auto.click();
      await expect(page.locator("html")).toHaveAttribute("data-theme", colorScheme);
      const picker = theme.getByTitle("Change theme");
      await picker.click();
      await expect(theme.locator('[id^="theme-option-"]')).toHaveCount(20);
      const popup = theme.locator("#theme-selector-dropdown");
      const box = (await popup.boundingBox())!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(width);
      const open = await new AxeBuilder({ page }).include("#theme-selector").analyze();
      expect(open.violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      await page.keyboard.press("Escape");
      await expect(picker).toBeFocused();
      await expect(popup).toBeHidden();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    });
  }
}

for (const width of [390, 1280]) {
  test(`Saved palette and unavailable hosts ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
    const data = settingsResponses();
    const saved = [{ id: "studio-1", name: "Studio" + "o".repeat(70), isDark: true,
      cssVars: { "--bg": "#1b1b1b" }, createdAt: "2026-01-01" }];
    let release!: () => void;
    const waiting = new Promise<void>(resolve => { release = resolve; });
    await page.route("**/api/**", async route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/staff/host-settings") await waiting;
      const unavailable = path === "/api/staff/host-settings" || path === "/api/push/vapid-public-key";
      await route.fulfill({ status: unavailable ? 503 : 200, json: data[path] ?? {} });
    });
    await page.goto("/settings#theme");
    const loading = page.getByTestId("host-settings-loading");
    await expect(loading).toContainText("Loading");
    release();
    await expect(loading.getByRole("alert")).toBeAttached();
    await expect(page.getByTestId("host-settings-save")).toHaveCount(0);
    await page.evaluate(themes => {
      localStorage.setItem("runner-dashboard:custom-themes", JSON.stringify(themes));
      localStorage.setItem("runner-dashboard:theme-mode", themes[0].id);
    }, saved);
    await page.reload();
    const picker = page.getByTitle("Change theme", { exact: true });
    await expect(picker).toHaveText(/Studio/);
    expect(await picker.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    const root = page.locator("html");
    await expect(root).toHaveAttribute("data-theme", "dark");
    await page.locator(".settings-modes").getByRole("button", { name: "Auto" }).press("Enter");
    await expect(root).toHaveAttribute("data-theme", "light");
    await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
    await expect(root).toHaveAttribute("data-theme", "dark");
    await picker.press("Enter");
    const option = page.getByRole("button", { name: "Select saved theme Studio" });
    expect(await option.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await option.press("Enter");
    await expect(picker).toBeFocused();
    await page.reload();
    await expect(picker).toHaveText(/Studio/);
    expect(await picker.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    expect(await root.evaluate(el => el.style.getPropertyValue("--bg"))).toBe("#1b1b1b");
    expect(await page.evaluate(() => JSON.parse(localStorage.getItem("runner-dashboard:custom-themes")!))).toEqual(saved);
  });
}
