// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FLOW_METRICS, stubFetch } from "../../__tests__/fleetCommandTestHelpers";
import { FleetCommandPage } from "../FleetCommandPage";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each([[48, false], [48.01, true]])("applies the server rule at %s hours", async (max_hours, breach) => {
  const row = FLOW_METRICS.repos[0];
  const repos = [{ ...row, open_pr_age: { ...row.open_pr_age, max_hours, over_rule_hours: Number(breach) } }];
  stubFetch(url => url === "/api/v1/fleet/flow-metrics"
    ? { status: 200, body: { ...FLOW_METRICS, pr_age_rule_hours: 48, repos } }
    : undefined);
  render(<FleetCommandPage />);
  const pending = await screen.findByText("Pending 2");
  expect(pending).toHaveAttribute("data-breach", String(breach));
  const area = within(screen.getByRole("region", { name: "Command summary" }));
  expect(area.getByRole("status")).toHaveTextContent(breach ? "Attention 1" : "Attention 0");
  expect(area.getByText("Paused unknown")).toBeVisible();
  expect(screen.getByText(">48h")).toBeVisible();
  const table = within(screen.getByTestId("flow-metrics-table"));
  expect(table.getAllByRole("cell").map(cell => cell.getAttribute("data-field")))
    .toEqual(table.getAllByRole("columnheader").map(header => header.textContent));
});

it("does not announce a healthy fleet on unavailable telemetry", async () => {
  stubFetch(url => url.includes("flow-metrics") ? { status: 503, body: {} } : undefined);
  render(<FleetCommandPage />);
  await screen.findByText("Failed to load flow metrics");
  const summary = screen.getByRole("region", { name: "Command summary" });
  expect(summary).toHaveTextContent("Pending unknown");
  expect(summary).toHaveTextContent("Attention unknown");
  expect(summary).not.toHaveTextContent("Paused 0");
});

it("does not count an old paused state as a fresh operator signal", async () => {
  const hosts = [{ host: "Sample", online: true, stale: true, repos: [
    { repo: "Example", lanes: [{ session: "A", status: "Paused" }] },
  ] }];
  stubFetch(url => url.includes("host-lanes") ? { status: 200, body: { hosts } } : undefined);
  render(<FleetCommandPage />);
  expect(await screen.findByText(/Stale · last sample unknown/)).toBeVisible();
  expect(screen.getByText("Paused unknown")).toBeVisible();
});

it("marks the last successful PR sample stale after a refresh fails", async () => {
  const generated_at = new Date(Date.now() - 14 * 60_000).toISOString();
  let ok = true;
  stubFetch(url => url.includes("flow-metrics")
    ? { status: ok ? 200 : 503, body: ok ? { ...FLOW_METRICS, generated_at } : {} }
    : undefined);
  render(<FleetCommandPage />);
  await screen.findByText("Pending 2");
  const refresh = screen.getByRole("button", { name: "Refresh summary" });
  expect(refresh).toBeEnabled();
  ok = false;
  fireEvent.click(refresh);
  expect(await screen.findByText(/PRs stale · last sample 14m ago/i)).toBeVisible();
  expect(screen.getByText("Pending unknown")).toBeVisible();
});

it.each([
  { age: null, pending: "unknown" },
  { age: { count: -1, over_rule_hours: 1, max_hours: 90 }, pending: "unknown" },
  { age: { count: 0.5, over_rule_hours: 1, max_hours: 90 }, pending: "unknown" },
  { age: { count: 2, over_rule_hours: 3, max_hours: null }, pending: "2" },
  { age: { count: 2, over_rule_hours: -1, max_hours: null }, pending: "2" },
])("keeps invalid PR age evidence out of alerts for $age", async ({ age, pending }) => {
  const repos = [{ ...FLOW_METRICS.repos[0], open_pr_age: age, aging_prs: [] }];
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { ...FLOW_METRICS, repos } } : undefined);
  render(<FleetCommandPage />);
  const row = await screen.findByTestId("flow-metrics-row-Runner_Dashboard");
  const summary = within(screen.getByRole("region", { name: "Command summary" }));
  expect(summary.getByText("Pending " + pending)).toHaveAttribute("data-breach", "false");
  expect(summary.getByRole("status")).toHaveTextContent("Attention unknown");
  expect(summary.queryByRole("link")).not.toBeInTheDocument();
  expect(within(row).getAllByRole("cell")[2]).toHaveTextContent("—");
});

it("honours the measured breach when the reported maximum rounds to the limit", async () => {
  const row = FLOW_METRICS.repos[0];
  const repos = [{ ...row, open_pr_age: { ...row.open_pr_age, max_hours: 72, over_rule_hours: 1 } }];
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { ...FLOW_METRICS, repos } } : undefined);
  render(<FleetCommandPage />);
  expect(await screen.findByText("Pending 2")).toHaveAttribute("data-breach", "true");
  expect(screen.getByText("Attention 1")).toBeVisible();
});

it.each([
  { count: 0, max_hours: null, attention: 0 },
  { count: 2, max_hours: 72, attention: 0 },
  { count: 2, max_hours: 73, attention: 1 },
])("supports reports without an overdue count: $count PRs, max $max_hours", async ({ count, max_hours, attention }) => {
  const repos = [{ ...FLOW_METRICS.repos[0], open_pr_age: { count, max_hours }, aging_prs: [] }];
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { ...FLOW_METRICS, repos } } : undefined);
  render(<FleetCommandPage />);
  expect(await screen.findByText("Pending " + count)).toHaveAttribute("data-breach", String(attention > 0));
  expect(screen.getByText("Attention " + attention)).toBeVisible();
});

it.each(["broken", [null], [{ repo: "Sample" }]].map(repos => ({ repos })))(
  "treats an invalid repository list as unavailable: $repos", async ({ repos }) => {
    stubFetch(url => url.includes("flow-metrics")
      ? { status: 200, body: { ...FLOW_METRICS, repos } } : undefined);
    render(<FleetCommandPage />);
    expect(await screen.findByText("PR data unavailable")).toBeVisible();
    expect(screen.getByText("Attention unknown")).toBeVisible();
    expect(screen.queryByTestId("flow-metrics-table")).not.toBeInTheDocument();
  },
);

it("keeps a measured age breach when an unrelated read fails", async () => {
  const row = FLOW_METRICS.repos[0];
  const repos = [{ ...row, error: "issue search failed",
    open_pr_age: { ...row.open_pr_age, count: 3, over_rule_hours: 2, max_hours: 300 } }];
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { ...FLOW_METRICS, complete: false, repos } } : undefined);
  render(<FleetCommandPage />);
  const table = await screen.findByTestId("flow-metrics-row-Runner_Dashboard");
  expect(within(table).getAllByRole("cell")[2]).toHaveTextContent(/^2/);
  const summary = within(screen.getByRole("region", { name: "Command summary" }));
  expect(summary.getByRole("status")).toHaveTextContent("Attention 1");
  expect(summary.getByRole("link", { name: "Review Runner_Dashboard" })).toBeVisible();
  expect(summary.getByText("Partial report")).toBeVisible();
});

it("treats a zero count beside a read error as unmeasured", async () => {
  const repos = [{ ...FLOW_METRICS.repos[0], error: "open PR read failed", aging_prs: [],
    open_pr_age: { count: 0, over_rule_hours: 0, max_hours: 0 } }];
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { ...FLOW_METRICS, complete: false, repos } } : undefined);
  render(<FleetCommandPage />);
  const row = await screen.findByTestId("flow-metrics-row-Runner_Dashboard");
  expect(within(row).getAllByRole("cell")[2]).toHaveTextContent("—");
  expect(screen.getByText("Attention unknown")).toBeVisible();
});

it.each([
  { status: 503, body: {} },
  { status: 200, body: { available: false, reason: "no data" } },
])("shows no age limit when the server limit is unknown: $status", async response => {
  stubFetch(url => url.includes("flow-metrics") ? response : undefined);
  render(<FleetCommandPage />);
  await screen.findByText("PR data unavailable");
  const summary = screen.getByRole("region", { name: "Command summary" });
  expect(within(summary).getByText("Age limit").nextElementSibling).toHaveTextContent(/^—$/);
});
