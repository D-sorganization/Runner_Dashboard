import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { FleetStatusBanner } from "../FleetStatusBanner";
import { KpiHeader } from "../KpiHeader";

afterEach(cleanup);
const ready = { runnersLoaded: true, nodesLoaded: true };

it("renders six real runner metrics and preserves a measured zero", () => {
  render(<FleetStatusBanner {...ready} stats={{ queued: 0, queued_count: 7, success_rate: 0 }} />);
  const strip = within(screen.getByRole("region", { name: "Fleet summary" }));
  expect(strip.getAllByRole("definition")).toHaveLength(6);
  expect(strip.getByText("0%")).toBeTruthy();
  expect(screen.getByRole("link", { name: /Action queue 0 queued/i }).getAttribute("href")).toBe("/work");
});

it.each([undefined, -1, NaN, Infinity, "5", [], {}])("never fabricates a queue count from %j", queued => {
  render(<FleetStatusBanner {...ready} stats={{ queued }} />);
  expect(screen.getByRole("link", { name: /Action queue unavailable/i })).toBeTruthy();
});

it("keeps a stale age out of the live announcement on repeated samples", () => {
  const view = (ageMinutes: number) => <FleetStatusBanner {...ready} isStale ageMinutes={ageMinutes} />;
  const { rerender } = render(view(14));
  const status = screen.getByRole("status");
  const before = status.textContent;
  expect(screen.getByText("Stale · 14m")).toBeTruthy();
  rerender(view(15));
  expect(screen.getByText("Stale · 15m")).toBeTruthy();
  expect(status.textContent).toBe(before);
  rerender(<FleetStatusBanner {...ready} />);
  expect(status.textContent).toContain("Fleet Operational");
});

it("keeps mobile machine counts distinct from runner counts", () => {
  render(<KpiHeader total={5} online={4} busy={1} offline={1} />);
  expect(screen.getAllByRole("definition")).toHaveLength(4);
  expect(screen.getByRole("heading", { name: "Machines" })).toBeTruthy();
});

it("limits queue announcements to changes and masks stale statistics", () => {
  const view = (queued: number, stale = false) =>
    <FleetStatusBanner {...ready} stats={{ queued, stale, success_rate: 99 }} />;
  const { rerender } = render(view(2));
  const link = screen.getByRole("link", { name: /Action queue/ });
  expect(link.getAttribute("aria-live")).toBe("polite");
  const updates = new MutationObserver(() => {});
  updates.observe(link, { childList: true, characterData: true, subtree: true });
  rerender(view(2));
  expect(updates.takeRecords()).toHaveLength(0);
  rerender(view(3));
  expect(updates.takeRecords()).toHaveLength(1);
  rerender(view(3, true));
  expect(link.textContent).toContain("Unavailable");
  expect(screen.queryByText("99%")).toBeNull();
  updates.disconnect();
});

it.each([0, -1, 0.5, NaN, Infinity, null, "1", [], {}])("masks a rate without a valid run sample (%j)", runs_completed => {
  render(<FleetStatusBanner {...ready} stats={{ queued: 2, runs_completed, success_rate: 0 }} />);
  const metrics = screen.getAllByRole("definition");
  expect(metrics[4].textContent).toBe("2");
  expect(metrics[5].textContent).toBe("—");
  expect(metrics[5].parentElement?.dataset.alert).toBe("false");
});

it("marks a measured zero as an alert when every completed run failed", () => {
  render(<FleetStatusBanner {...ready} stats={{ runs_completed: 2, success_rate: 0 }} />);
  expect(screen.getByText("0%").parentElement?.dataset.alert).toBe("true");
});
