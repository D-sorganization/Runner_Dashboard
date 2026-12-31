import { expect, test, type Page } from "@playwright/test";
import { overviewResponses } from "./fakes/rams";

test.use({
  serviceWorkers: "block",
  contextOptions: { reducedMotion: "reduce" },
  locale: "en-US",
  timezoneId: "America/Los_Angeles",
});

test.afterEach(async ({ page }) => {
  expect(await page.pageErrors()).toEqual([]);
});

async function mockDashboard(page: Page, baseURL: string, data: Record<string, unknown>) {
  const local = new URL(baseURL);
  expect(["localhost", "127.0.0.1", "[::1]"]).toContain(local.hostname);
  data["/api/auth/me"] = { id: "fixture", type: "user", name: "Example", roles: [] };
  await page.clock.setFixedTime(new Date("2026-01-01T12:00:00Z"));
  await page.context().route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== local.origin) return route.abort();
    if (url.pathname.startsWith("/api/")) return route.fulfill({ json: data[url.pathname] ?? {} });
    return route.continue();
  });
}

test("Fleet keeps other sources usable while a diagnostic or phone queue count is pending", async ({
  page, baseURL, isMobile,
}) => {
  const pr = { number: 42, title: "Build", url: "https://example.invalid/demo/pull/42" };
  const orphan = { number: 43, title: "Test", url: "https://example.invalid/demo/pull/43" };
  const lane = { session: "lane-a", agent: "Example", status: isMobile ? "paused" : "running", prs: [pr] };
  const data = overviewResponses("pending");
  data["/api/coordination/host-lanes"] = {
    hosts: [
      { host: "Sample", online: true, repos: [{ repo: "Demo", lanes: [lane] }] },
      { host: "Late", stale: true, _sampled_at: "2026-01-01T11:46:00Z", repos: [] },
    ],
    unattributed: { repos: [{ repo: "Demo", prs: [orphan] }] },
  };
  const providers = ["claude", "codex", "antigravity", "cursor-agent", "grok", "qwen", "muse"];
  data["/api/usage"] = { providers: providers.map(provider => ({
    provider, observed: null, used_percent: provider === "codex" ? 0 : null,
    limit_label: provider === "codex" ? "100% of weekly window" : "Unknown",
    resets_at: provider === "grok" ? "2026-01-02T00:00:00Z" : null,
  })) };
  await mockDashboard(page, baseURL!, data);
  await page.context().route(pr.url, r => r.fulfill({ body: "Synthetic PR 42", contentType: "text/plain" }));
  // Phone Fleet reads the lanes for its Paused signal and does not mount the audit.
  const delayed = isMobile ? "/api/stats" : "/api/runner-routing-audit";
  data["/api/runner-routing-audit"] = { violations: [], last_checked: "2026-01-01T11:53:00Z" };
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  await page.route("**" + delayed, async route => {
    await held;
    await route.fulfill({ json: data[delayed] });
  });
  const signals = page.getByRole("status", { name: "Fleet signals" });
  const audit = page.getByRole("region", { name: "Fleet Alerts & Billing Audit" });
  const host = page.getByTestId("fleet-host-row-Sample");
  try {
    await Promise.all([page.waitForRequest("**" + delayed), page.goto("/fleet")]);
    if (isMobile) {
      await expect(signals).toContainText(/Pending ….*Paused 1/);
      await expect(page.getByRole("article", { name: "Sample capacity tile" })).toBeVisible();
    } else {
      await expect(audit.getByRole("status")).toContainText("Checking alerts");
      await expect(host).toContainText(/Demo.*lane-a.*running/);
      await expect(page.getByRole("region", { name: "Fleet summary" })).toContainText("100%");
      await expect(page.getByTestId("fleet-host-row-Late")).toContainText(/Stale.*11:46:00Z/);
      await expect(page.getByTestId("fleet-unattributed-row").getByRole("link", { name: "#43 Test" }))
        .toHaveAttribute("href", orphan.url);
      await expect(page.getByTestId(/^provider-usage-row-/)).toHaveCount(7);
      const unknown = page.getByTestId("provider-usage-row-grok");
      await expect(unknown).toContainText(/Limit: Unknown.*Observed usage unknown.*Reset: 2026-01-02T00:00:00Z/);
      await expect(unknown).not.toContainText("%");
      await expect(unknown.getByRole("progressbar")).toHaveCount(0);
      await expect(page.getByTestId("provider-usage-row-muse")).toContainText("Reset: Unknown");
      await expect(page.getByTestId("provider-usage-row-codex").getByRole("progressbar"))
        .toHaveAttribute("aria-valuenow", "0");
      const opened = page.waitForEvent("popup");
      await host.getByRole("link", { name: "#42 Build" }).click();
      const popup = await opened;
      await expect(popup.locator("body")).toHaveText("Synthetic PR 42");
      await popup.close();
      await expect(audit.getByRole("status")).toContainText("Checking alerts");
    }
  } finally {
    release();
  }
  if (isMobile) {
    await expect(signals).toContainText(/Pending 2.*Paused 1/);
  } else {
    await expect(audit).toContainText("Last checked: 3:53:00 AM");
    await expect(host.getByRole("link", { name: "#42 Build" })).toBeVisible();
  }
});

test("Delivery keeps the UTC midnight gap between a zero median and a later merge", async ({ page, baseURL }) => {
  const data = overviewResponses("healthy");
  const before = "2025-12-31T23:00:00Z";
  const after = "2026-01-01T01:00:00Z";
  data["/api/v1/metrics/summary"] = {
    hourly_buckets: [
      { hour_start: before, merges: 1, median_cycle_seconds: 0 },
      { hour_start: after, merges: 2, median_cycle_seconds: 5400 },
    ],
    hourly_repos: { [before]: { Demo: 1 }, [after]: { Demo: 2 } },
    weekly_trends: [], pr_drill_down: [], summary: { prs: 3, merged: 3 }, groupings: { by_role: [] },
  };
  await mockDashboard(page, baseURL!, data);
  await page.goto("/fleet/insights");
  await page.getByRole("tab", { name: "Delivery" }).click();
  const throughput = page.getByRole("slider", { name: "Deliverables per hour" });
  const cycle = page.getByRole("slider", { name: "Cycle hours by stage" });
  await expect(cycle).toBeVisible();
  // These two isolated median samples must not be joined across the missing hour.
  await expect(cycle.locator("svg circle")).toHaveCount(2);
  await expect(cycle.locator("svg polyline")).toHaveCount(0);
  for (const [key, utc, merges, median] of [
    ["End", "2026-01-01 01:00", "2", "1.5h"],
    ["ArrowLeft", "2026-01-01 00:00", "unavailable", "unavailable"],
    ["ArrowLeft", "2025-12-31 23:00", "1", "0h"],
  ]) {
    await throughput.press(key);
    await expect(throughput).toHaveAttribute("aria-valuetext", `${utc}, Demo ${merges}`);
    await cycle.press(key);
    await expect.poll(async () => (await cycle.getAttribute("aria-valuetext"))?.split(", ").slice(0, 2))
      .toEqual([utc, "Median " + median]);
  }
});

test("Inventory distinguishes zero, missing and stale CPU, RAM and storage", async ({ page, baseURL }) => {
  const data = overviewResponses("healthy");
  data["/api/fleet/nodes"] = { nodes: [
    { name: "Sample", online: true, system: {
      timestamp: "2026-01-01T11:59:55Z", cpu: { percent: 0 }, memory: {},
      storage: [{ device: "Empty", percent: 0 }, { device: "Missing" }],
    } },
    { name: "Late", online: true, system: {
      timestamp: "2026-01-01T11:46:00Z", cpu: { percent: 78 }, memory: { percent: 56 },
      storage: [{ device: "Old", percent: 94 }],
    } },
  ] };
  await mockDashboard(page, baseURL!, data);
  await page.goto("/fleet#machines");
  const table = page.getByRole("table", { name: "Machine inventory" });
  await expect(table).toContainText("CPU 0% · RAM Unknown");
  await table.getByRole("button", { name: "expand Sample telemetry" }).click();
  await expect(table).toContainText("Empty: 0%");
  await expect(table).toContainText("Missing: Unknown");
  await expect(table.getByRole("row").filter({ hasText: "Late" })).toContainText("Stale");
  await table.getByRole("button", { name: "expand Late telemetry" }).click();
  await expect(table).toContainText("Old: Unknown");
  await expect(table).not.toContainText(/78%|56%|94%/);
});
