// @vitest-environment jsdom
/**
 * Touch-target contract for the Fleet filter pill (#5246, WP-6b).
 *
 * The Pill primitive hard-codes `height: 20px`, which silently wins over any
 * `minHeight` a caller passes: the Fleet filter pills rendered 20px tall on a
 * phone even though StatusPill asked for 32px. WP-6b requires >=44px targets,
 * so StatusPill must override height/minHeight/minWidth with the shared
 * `--mobile-hit-target` token (44px).
 */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { StatusPill } from "../StatusPill";

afterEach(cleanup);

describe("StatusPill touch target (#5246)", () => {
  it("sizes the filter pill to the 44px mobile hit target in every dimension", () => {
    render(<StatusPill count={3} label="Online" onClick={vi.fn()} selected status="online" />);
    const pill = screen.getByRole("button", { name: /Online/ });
    expect(pill.style.height).toBe("var(--mobile-hit-target)");
    expect(pill.style.minHeight).toBe("var(--mobile-hit-target)");
    expect(pill.style.minWidth).toBe("var(--mobile-hit-target)");
  });

  it("keeps the visible text label and pressed state", () => {
    render(<StatusPill count={3} label="Online" onClick={vi.fn()} selected status="online" />);
    const pill = screen.getByRole("button", { name: /Online/ });
    expect(pill).toHaveTextContent("Online");
    expect(pill).toHaveAttribute("aria-pressed", "true");
  });
});
