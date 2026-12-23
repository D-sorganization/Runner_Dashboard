import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

// The app registers a service worker that reloads the page under SW control,
// whose fetches bypass page.route mocks (same guard as rams-baseline.spec.ts).
test.use({ serviceWorkers: "block" });

for (const width of [1440, 1280, 1180, 390]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Stat and mobile status ${width} ${colorScheme}`, async ({ page }, info) => {
      const mobile = width === 390;
      await page.setViewportSize({ width, height: mobile ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const run = { id: 1, name: "Sample build", repository: { name: "Example" }, head_branch: "main" };
      const lane = { session: "A", status: "paused" };
      const sample = (name: string, timestamp: string) => ({
        name, online: true, system: { timestamp, cpu: { percent: 95 }, memory: { percent: 40 } },
      });
      const data: Record<string, unknown> = {
        "/api/queue": { in_progress: [run], queued: [{ ...run, id: 2 }], total: 2 },
        "/api/stats": { queued: 1 },
        "/api/coordination/host-lanes": {
          hosts: [{ host: "Sample", online: true, repos: [{ repo: "Example", lanes: [lane] }] }],
        },
        "/api/fleet/nodes": { nodes: [
          sample("Sample", "2026-01-01T11:46:00Z"), sample("Second", "2026-01-01T11:59:55Z"),
        ] },
      };
      await page.route("**/api/**", route =>
        route.fulfill({ json: data[new URL(route.request().url()).pathname] ?? {} }));
      await page.goto(mobile ? "/fleet" : "/work");
      const area = page.locator(mobile ? ".fleet-mobile" : ".stat-row").first();
      await expect(area).toContainText(mobile ? "Sample" : "In Progress");
      if (!mobile) await expect(area.locator(".stat-value").first()).toHaveText("1");
      if (mobile) await expect(area.getByRole("status", { name: "Fleet signals" })).toContainText(/Pending 1.*Paused 1/);
      await page.screenshot({ path: info.outputPath("review.png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888" });
      if (mobile) {
        const status = area.getByRole("status", { name: "Fleet signals" });
        await expect(status).toBeVisible();
        const tree = await area.ariaSnapshot();
        for (const text of ["Pending 1", "Paused 1", "Attention 1", "Stale", "last sample 14m ago"])
          expect(tree).toContain(text);
        const updates = await status.evaluateHandle(el => {
          const mutations: string[] = [];
          new MutationObserver(() => mutations.push(el.textContent ?? ""))
            .observe(el, { subtree: true, childList: true, characterData: true });
          return mutations;
        });
        const poll = async (minute: number) => {
          await page.clock.setFixedTime(new Date(Date.UTC(2026, 0, 1, 12, 0, minute * 60)));
          const received = page.waitForResponse(r => r.url().endsWith("/api/stats"));
          await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
          await received;
        };
        await poll(1);
        await expect(area).toContainText("last sample 15m ago");
        expect(await updates.jsonValue()).toEqual([]);
        data["/api/stats"] = { queued: 2 };
        await poll(1.5);
        await expect(status).toContainText("Pending 2");
        expect(await updates.jsonValue()).toHaveLength(1);
        const buttons = area.getByRole("group", { name: "Filter by status" }).getByRole("button");
        await buttons.first().focus();
        await page.keyboard.press("Tab");
        await expect(buttons.nth(1)).toBeFocused();
        await expect(buttons.nth(1)).toHaveCSS("outline-style", "solid");
        await page.keyboard.press("Space");
        await expect(buttons.nth(1)).toHaveAttribute("aria-pressed", "true");
      } else {
        for (const value of await area.locator(".stat-value").all()) {
          await expect(value).toHaveClass("stat-value");
          expect(await value.evaluate(el => getComputedStyle(el).color))
            .toBe(colorScheme === "dark" ? "rgb(236, 235, 231)" : "rgb(28, 28, 26)");
        }
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.filter(v => ["critical", "serious"].includes(v.impact ?? ""))
        .map(v => [v.id, v.nodes.map(node => node.target)])).toEqual([]);
    });
  }
}

// Sample rendered pixels, including the translucent stage wash. Adjacent fills
// cannot carry meaning on their own, so the essential mark is the ink boundary.
for (const colorScheme of ["light", "dark"] as const) {
  test(`Mineral stage boundaries under vision simulation: ${colorScheme}`, async ({ page }) => {
    await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
    await page.route("**/api/**", r => r.fulfill({ json: {} }));
    await page.goto("/fleet");
    await expect(page.locator("html")).toHaveAttribute("data-theme", colorScheme);
    await page.evaluate(() => {
      const grid = document.createElement("div");
      grid.id = "mineral-test";
      grid.style.cssText = "display:flex;width:280px;background:var(--bg)";
      for (let stage = 1; stage <= 7; ++stage) {
        const fill = document.createElement("div");
        fill.style.cssText = `width:40px;height:32px;background:var(--st-${stage});opacity:var(--chart-fill-stage)`;
        grid.append(fill);
      }
      const edge = document.createElement("div");
      edge.style.cssText = "height:6px;background:var(--ink);width:280px";
      const sample = document.createElement("div");
      sample.style.width = "280px";
      sample.append(grid, edge);
      document.body.replaceChildren(sample);
    });
    const dev = await page.context().newCDPSession(page);
    for (const type of ["none", "protanopia", "deuteranopia", "tritanopia", "achromatopsia"] as const) {
      await dev.send("Emulation.setEmulatedVisionDeficiency", { type });
      const png = await page.locator("#mineral-test").locator("..").screenshot({ scale: "css" });
      const ratios = await page.evaluate(async base64 => {
        const img = new Image();
        img.src = "data:image/png;base64," + base64;
        await img.decode();
        const ctx = document.createElement("canvas").getContext("2d")!;
        ctx.drawImage(img, 0, 0);
        function level(x: number, y: number) {
          const rgb = ctx.getImageData(x, y, 1, 1).data;
          return [0.2126, 0.7152, 0.0722].reduce((sum, weight, i) => {
            const c = rgb[i] / 255;
            return sum + weight * (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
          }, 0.05);
        }
        return Array.from({ length: 7 }, (_, i) => {
          const fill = level(i * 40 + 20, 16), edge = level(i * 40 + 20, 35);
          return Math.max(fill, edge) / Math.min(fill, edge);
        });
      }, png.toString("base64"));
      for (const ratio of ratios) expect(ratio, type).toBeGreaterThanOrEqual(3);
    }
  });
}
