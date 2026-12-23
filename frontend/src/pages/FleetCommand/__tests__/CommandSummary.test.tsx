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
