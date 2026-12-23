// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DeliveryCharts } from "../DeliveryCharts";

afterEach(cleanup);
const hour_start = "2026-01-01T05:00:00Z";
const bucket = { hour_start, merges: 3, median_cycle_seconds: 3600 };

it("keeps measured totals without inventing a stage allocation", () => {
  const { container } = render(<DeliveryCharts hourly_buckets={[bucket]} />);
  expect(screen.getByText(/Stage durations unavailable/)).toBeVisible();
  expect(container.querySelectorAll("polygon")).toHaveLength(0);
  expect(screen.getByRole("table")).toHaveTextContent("1h");
  expect(screen.getByRole("button", { name: /Active work/ })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Median" })).toBeEnabled();
});

it("keeps zero in the table but breaks the area at missing samples", () => {
  const stage_seconds = { 1: 0, 2: 60, 3: 120, 4: 70, 5: 300, 6: 120, 7: 600 };
  const { container } = render(<DeliveryCharts hourly_buckets={[
    { ...bucket, stage_seconds },
    { ...bucket, hour_start: "2026-01-01T07:00:00Z", stage_seconds },
  ]} />);
  expect(screen.getByRole("table")).toHaveTextContent("0h");
  expect(container.querySelectorAll("polygon")).toHaveLength(0);
});

it("has a readable fallback for an empty or older API", () => {
  render(<DeliveryCharts />);
  expect(screen.getByText(/No hourly samples/)).toBeVisible();
});

it("keeps three streams and preserves the hour total when grouping other repos", () => {
  render(<DeliveryCharts hourly_buckets={[{ ...bucket, merges: 10 }]}
    hourly_repos={{ [hour_start]: { D: 1, A: 2, B: 3, C: 4 } }} />);
  expect(screen.getByRole("slider", { name: "Deliverables per hour" })).toHaveAttribute(
    "aria-valuetext", expect.stringContaining("A 2, B 3, Other repos 5"));
});

it.each([[-1, 4], [1.5, 1.5], [NaN, 3], [Infinity, 1], [1, 1]])(
  "keeps the fleet total when repo counts %s and %s cannot support the breakdown", (A, B) => {
    render(<DeliveryCharts hourly_buckets={[bucket]} hourly_repos={{ [hour_start]: { A, B } }} />);
    expect(screen.getByRole("slider", { name: "Deliverables per hour" })).toHaveAttribute(
      "aria-valuetext", expect.stringContaining("Merged 3"));
    expect(screen.getByRole("button", { name: "Merged" })).toBeEnabled();
  },
);

it.each([-1, 1.5, NaN, Infinity, Number.MAX_SAFE_INTEGER + 1])(
  "leaves invalid merge count %s unavailable without losing the measured median", merges => {
    const { container } = render(<DeliveryCharts hourly_buckets={[{ ...bucket, merges }]} />);
    expect(container.querySelectorAll("rect")).toHaveLength(0);
    expect(screen.getByRole("slider", { name: "Deliverables per hour" })).toHaveAttribute(
      "aria-valuetext", expect.stringContaining("Merged unavailable"));
    expect(screen.getByRole("table")).toHaveTextContent("1h");
  },
);

it("ignores a malformed bucket instead of shifting the hour grid off the UTC boundary", () => {
  render(<DeliveryCharts hourly_buckets={[bucket, { ...bucket, merges: 8, hour_start: "2026-01-01T06:30:00Z" }]} />);
  expect(screen.getByRole("table")).toHaveTextContent("2026-01-01 05:00");
  expect(screen.getByRole("slider", { name: "Deliverables per hour" })).toHaveAttribute(
    "aria-valuetext", expect.stringContaining("Merged 3"));
});

it.each(['null', '{}', '[null]', '[{"hour_start":"invalid"}]'])(
  "shows an empty chart state for malformed hourly data %j", input => {
    render(<DeliveryCharts hourly_buckets={JSON.parse(input)} />);
    expect(screen.getByText(/No hourly samples/)).toBeVisible();
  },
);

it("still reports a measured zero when the breakdown is null", () => {
  render(<DeliveryCharts hourly_buckets={[{ ...bucket, merges: 0 }]} hourly_repos={JSON.parse("null")} />);
  expect(screen.getByRole("slider", { name: "Deliverables per hour" })).toHaveAttribute(
    "aria-valuetext", expect.stringContaining("Merged 0"));
});
