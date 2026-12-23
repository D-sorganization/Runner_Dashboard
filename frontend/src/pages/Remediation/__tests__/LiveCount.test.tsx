// @vitest-environment jsdom
/**
 * LiveCount announces a changed count once and stays silent on unchanged
 * polls (WP-12, #5256): live regions must announce transitions only.
 */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LiveCount } from "../LiveCount";

afterEach(cleanup);

describe("LiveCount", () => {
  it("stays silent on first render", () => {
    render(<LiveCount count={2} noun="failed run" />);
    expect(screen.getByRole("status")).toHaveTextContent("");
  });

  it("announces a changed count exactly once", () => {
    const { rerender } = render(<LiveCount count={2} noun="failed run" />);
    rerender(<LiveCount count={3} noun="failed run" />);
    expect(screen.getByRole("status")).toHaveTextContent("3 failed runs");
    // An unchanged poll (same count) must not rewrite the announcement.
    const announced = screen.getByRole("status").textContent;
    rerender(<LiveCount count={3} noun="failed run" />);
    expect(screen.getByRole("status").textContent).toBe(announced);
  });

  it("clears previous counts without announcing a false zero on unavailable data", () => {
    const { rerender } = render(<LiveCount count={1} noun="failed run" />);
    rerender(<LiveCount count={2} noun="failed run" />);
    expect(screen.getByRole("status")).toHaveTextContent("2 failed runs");
    rerender(<LiveCount count={null} noun="failed run" />);
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("uses a singular noun for one item", () => {
    const { rerender } = render(<LiveCount count={0} noun="open PR" />);
    rerender(<LiveCount count={1} noun="open PR" />);
    expect(screen.getByRole("status")).toHaveTextContent("1 open PR");
  });
});
