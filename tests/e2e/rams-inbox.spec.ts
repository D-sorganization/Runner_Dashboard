import { expect, test, type Locator } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { overviewResponses } from "./fakes/rams";

test.use({ hasTouch: true, reducedMotion: "reduce", serviceWorkers: "block" });

function inboxResponses() {
  const data = overviewResponses("healthy");
  const base = "/api/v1/staff";
  const sources = [
    "approval", "needs_input", "escalation", "board_proposal",
    "auth_sign_in", "auth_sign_in", "project_decision", "project_decision",
  ];
  const items = sources.map((source, i) => ({
    source, id: String(i), title: "Review changes", severity: "high",
    summary: "Check the sample batch before release.", metadata: { repo: "Example" },
    link: "/staff?thread=review", created_at: "2026-01-01T11:30:00Z",
  }));
  data["/api/auth/me"] = { id: "sample", name: "Example", type: "user", roles: ["viewer"] };
  data[base + "/barb/status"] = { role: "primary", degraded: false, fenced: false };
  data[base + "/roster"] = { roles: [{ name: "rd-barb", title: "Coordinator", valid: true }] };
  data["/api/staff/quota"] = { providers: [] };
  data["/api/staff/usage/snapshot"] = { providers: [], snapshot_stale: false };
  data[base + "/board"] = { machine: "Example", running: [], queued: [], recent: [] };
  data[base + "/inbox"] = {
    items, count: items.length, sources: {}, generated_at: "2026-01-01T12:00:00Z",
    counts: { total: items.length, approvals: 1, needs_input: 1, escalations: 1,
      board_proposals: 1, auth_sign_ins: 2, project_decisions: 2 },
  };
  return data;
}

async function checkTargets(region: Locator) {
  const small = await region.locator("button:visible, a:visible, summary:visible").evaluateAll(controls =>
    controls.filter(el => {
      const rect = el.getBoundingClientRect();
      return Math.min(rect.width, rect.height) < 44;
    }).map(el => el.getAttribute("data-testid") ?? el.textContent),
  );
  expect.soft(small).toEqual([]);
  expect.soft(await region.evaluate(el => el.scrollWidth - el.clientWidth)).toBe(0);
}

for (const width of [320, 390, 1180, 1280, 1440]) {
  for (const colorScheme of ["light", "dark"] as const) {
    test(`Inbox ${width} ${colorScheme}`, async ({ page }, info) => {
      const phone = width <= 390;
      await page.setViewportSize({ width, height: phone ? 844 : 900 });
      await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
      await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
      const data = inboxResponses();
      await page.route("**/api/**", route => {
        const path = new URL(route.request().url()).pathname;
        return path.endsWith("/stream") ? route.fulfill({ status: 204 }) : route.fulfill({
          json: data[path] ?? { roles: [], messages: [], runs: [], items: [], threads: [], entries: [] },
        });
      });
      await page.goto("/staff");
      if (phone) await page.getByTestId("staff-mobile-tab-inbox").tap();
      else await page.locator(".staff__activity > summary").click();
      const panel = page.getByTestId("staff-inbox-panel");
      await expect(panel.getByTestId("inbox-total-badge")).toHaveText("8");
      const shot = (name: string) => page.screenshot({
        path: info.outputPath(name + ".png"), animations: "disabled",
        mask: [page.getByTestId("sidebar-footer")], maskColor: "#888888",
      });
      const checkAccessibility = async (selector: string) => {
        const { violations } = await new AxeBuilder({ page }).include(selector).analyze();
        expect.soft(violations.filter(v => ["serious", "critical"].includes(v.impact ?? ""))
          .map(v => [v.id, v.nodes.map(n => n.target)])).toEqual([]);
      };
      await checkAccessibility(".staff-inbox-panel");
      await shot("bar");
      if (phone) {
        await checkTargets(panel);
        const counts = (await panel.getByTestId("inbox-kind-counts").boundingBox())!;
        const actions = (await panel.getByTestId("request-briefing-btn").boundingBox())!;
        expect.soft(counts.y + counts.height).toBeLessThanOrEqual(actions.y);
      }
      const open = panel.getByTestId("inbox-open-btn");
      await open.tap();
      const drawer = page.getByRole("dialog", { name: "Waiting on you inbox" });
      const close = drawer.getByRole("button", { name: "Close inbox drawer" });
      await expect(close).toBeFocused();
      await expect(drawer.getByRole("link", { name: "Review" })).toHaveCount(8);
      await checkAccessibility("#staff-inbox-drawer");
      await shot("drawer");
      const tabs = drawer.getByRole("tablist");
      await checkTargets(drawer);
      const columns = await tabs.getByRole("tab").evaluateAll(elements =>
        new Set(elements.map(el => el.getBoundingClientRect().x)).size,
      );
      expect.soft(columns).toBe(width === 320 ? 2 : 3);
      expect.soft(await tabs.evaluate(el => el.scrollWidth - el.clientWidth)).toBe(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      await tabs.getByRole("tab", { name: /Proposals/ }).tap();
      await expect(drawer.getByRole("link", { name: "Review" })).toHaveCount(1);
      await page.keyboard.press("Tab");
      await expect(drawer.getByRole("link")).toBeFocused();
      await expect(drawer.getByRole("link")).toHaveCSS("outline-style", "solid");
      await page.keyboard.press("Tab");
      await expect(close).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(open).toBeFocused();
      if (phone) {
        const partial = {
          items: [], count: 0, sources: { approval: { status: "unavailable", count: 0 } },
        };
        await page.route("**/api/v1/staff/inbox", r => r.fulfill({ json: partial }));
        await panel.getByTestId("refresh-inbox-btn").tap();
        await expect(panel.getByTestId("inbox-degraded-banner")).toBeVisible();
        await checkTargets(panel);
        await expect(panel).not.toContainText("All clear");
      }
    });
  }
}
