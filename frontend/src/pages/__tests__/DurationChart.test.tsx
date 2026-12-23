// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DurationChart } from "../DurationChart";

afterEach(cleanup);
const sample = (day: number, p50_duration: number | null, p95_duration: number | null) =>
  ({ t: "2026-01-0" + day + "T00:00:00Z", p50_duration, p95_duration });

it("splits both paths on missing dates and only the affected path for nulls", () => {
  const { container } = render(<DurationChart series={[
    sample(1, 0, 5), sample(2, null, 8), sample(3, 25, null), sample(5, 10, 12),
  ]} />);
  const paths = container.querySelectorAll("path");
  expect(paths[0].getAttribute("d")?.match(/M/g)).toHaveLength(3);
  expect(paths[1].getAttribute("d")?.match(/M/g)).toHaveLength(2);
  expect(paths[1]).toHaveAttribute("stroke-dasharray");
  expect(container.querySelectorAll("circle")).toHaveLength(6);
  const slider = screen.getByRole("slider");
  expect(slider).toHaveAttribute("aria-valuemax", "4");
  fireEvent.keyDown(slider, { key: "Home" });
  expect(slider).toHaveAttribute("aria-valuetext", expect.stringContaining("P50 0s"));
  fireEvent.keyDown(slider, { key: "End" });
  expect(slider).toHaveAttribute("aria-valuenow", "4");
});

it("handles a single sample and rejects invalid dates", () => {
  render(<DurationChart series={[{ ...sample(1, 3, 4), t: "" }, sample(2, 0, null)]} />);
  expect(screen.getByRole("slider")).toHaveAttribute("aria-valuetext", expect.stringContaining("P95 unavailable"));
});
