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

it("keeps a measured breach when an unrelated read errored (#5289)", async () => {
  const row = FLOW_METRICS.repos[0];
  const repos = [{ ...row, error: "issue search failed",
    open_pr_age: { ...row.open_pr_age, count: 3, over_rule_hours: 2, max_hours: 300 },
    aging_prs: [{ number: 7, url: "https://example.com/pull/7", age_hours: 300, rule_hours: 48, action: "ci_diagnosis_or_iterate_or_close" }] }];
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { ...FLOW_METRICS, complete: false, pr_age_rule_hours: 48, repos } } : undefined);
  render(<FleetCommandPage />);
  const summary = within(await screen.findByRole("region", { name: "Command summary" }));
  expect(await summary.findByText("Pending 3")).toHaveAttribute("data-breach", "true");
  expect(summary.getByRole("status")).toHaveTextContent("Attention 1");
  expect(summary.getByText("Partial report")).toBeVisible();
  const review = summary.getByRole("link", { name: "Review Runner_Dashboard" });
  expect(review).toHaveAttribute("href", "#command-age-0");
  const tableRow = within(await screen.findByTestId("flow-metrics-row-Runner_Dashboard"));
  expect(tableRow.getByTestId("flow-aging-Runner_Dashboard")).toHaveTextContent("2");
  expect(tableRow.getByRole("link", { name: "#7" })).toBeVisible();
  expect(tableRow.getByText(/\(partial\)/)).toBeVisible();
  expect(tableRow.getByText(/review aging PRs/)).toBeVisible();
});

it("stays unknown when an errored row reports zero PRs (#5289)", async () => {
  const row = FLOW_METRICS.repos[0];
  const repos = [{ ...row, error: "open pulls failed",
    open_pr_age: { ...row.open_pr_age, count: 0, over_rule_hours: 0, max_hours: 0 }, aging_prs: [] }];
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { ...FLOW_METRICS, complete: false, repos } } : undefined);
  render(<FleetCommandPage />);
  const tableRow = within(await screen.findByTestId("flow-metrics-row-Runner_Dashboard"));
  const summary = within(screen.getByRole("region", { name: "Command summary" }));
  expect(summary.getByText("Pending unknown")).toHaveAttribute("data-breach", "false");
  expect(summary.getByRole("status")).toHaveTextContent("Attention unknown");
  expect(summary.queryByRole("link")).not.toBeInTheDocument();
  expect(tableRow.getAllByRole("cell")[1]).toHaveTextContent("— / —");
  expect(tableRow.getAllByRole("cell")[2]).toHaveTextContent("—");
  expect(tableRow.queryByTestId("flow-aging-Runner_Dashboard")).not.toBeInTheDocument();
});

it("shows the age limit as unknown after a failed refresh (#5289)", async () => {
  let ok = true;
  stubFetch(url => url.includes("flow-metrics")
    ? { status: ok ? 200 : 503, body: ok ? { ...FLOW_METRICS, pr_age_rule_hours: 48 } : {} }
    : undefined);
  render(<FleetCommandPage />);
  await screen.findByText("Pending 2");
  const limit = () => screen.getByText("Age limit").parentElement;
  expect(limit()).toHaveTextContent("48h");
  ok = false;
  fireEvent.click(screen.getByRole("button", { name: "Refresh summary" }));
  expect(await screen.findByText(/PRs stale/)).toBeVisible();
  expect(limit()).toHaveTextContent("unknown");
  expect(limit()).not.toHaveTextContent("72h");
});

it("does not invent an age limit the server did not send (#5289)", async () => {
  const row = FLOW_METRICS.repos[0];
  const repos = [{ ...row, open_pr_age: { count: 2, max_hours: 90 }, aging_prs: [] }];
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { ...FLOW_METRICS, pr_age_rule_hours: undefined, repos } } : undefined);
  render(<FleetCommandPage />);
  const summary = within(await screen.findByRole("region", { name: "Command summary" }));
  expect(await summary.findByText("Pending 2")).toBeVisible();
  expect(screen.getByText("Age limit").parentElement).toHaveTextContent("unknown");
  expect(summary.getByRole("status")).toHaveTextContent("Attention unknown");
  expect(summary.queryByRole("link")).not.toBeInTheDocument();
  expect(screen.queryByText(">72h")).not.toBeInTheDocument();
  const table = within(screen.getByTestId("flow-metrics-table"));
  expect(table.getAllByRole("cell").map(cell => cell.getAttribute("data-field")))
    .toEqual(table.getAllByRole("columnheader").map(header => header.textContent));
});

it("shows no age limit when flow metrics are unavailable (#5289)", async () => {
  stubFetch(url => url.includes("flow-metrics")
    ? { status: 200, body: { available: false, reason: "no data" } } : undefined);
  render(<FleetCommandPage />);
  await screen.findByText("PR data unavailable");
  expect(screen.getByText("Age limit").parentElement).toHaveTextContent("unknown");
});
