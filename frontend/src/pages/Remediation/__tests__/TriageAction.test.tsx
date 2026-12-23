// @vitest-environment jsdom
/**
 * Contract for the migrated recommended action (WP-12, #5256):
 * solid-ink primary with an explicit RECOMMENDED eyebrow, provider label and
 * an explicit (text, never colour-only) unavailable state.
 */
import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TriageAction } from "../TriageAction";

afterEach(cleanup);

describe("TriageAction", () => {
  it("renders the recommended provider with an explicit RECOMMENDED eyebrow", () => {
    render(
      <TriageAction providerLabel="Codex CLI" available onClick={vi.fn()} />,
    );
    const button = screen.getByRole("button", {
      name: "Fix this failed run with Codex CLI",
    });
    expect(button).toHaveClass("triage-action");
    expect(button).not.toBeDisabled();
    expect(button).toHaveTextContent("Recommended");
    expect(button).toHaveTextContent("Fix this failed run");
    expect(button).toHaveTextContent("Codex CLI");
  });

  it("calls onClick when the provider is available", () => {
    const onClick = vi.fn();
    render(
      <TriageAction providerLabel="Codex CLI" available onClick={onClick} />,
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: "Fix this failed run with Codex CLI",
      }),
    );
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it("disables the action and says Unavailable in text when the provider is not available", () => {
    const onClick = vi.fn();
    render(
      <TriageAction
        providerLabel="Codex CLI"
        available={false}
        onClick={onClick}
      />,
    );
    const button = screen.getByRole("button", {
      name: "Fix this failed run with Codex CLI",
    });
    expect(button).toBeDisabled();
    expect(button).toHaveTextContent("Codex CLI · Unavailable");
    fireEvent.click(button);
    expect(onClick).not.toHaveBeenCalled();
  });

  it("keeps an explicit disabled reason while dispatching", () => {
    render(
      <TriageAction
        providerLabel="Codex CLI"
        available
        dispatching
        onClick={vi.fn()}
      />,
    );
    const button = screen.getByRole("button", {
      name: "Fix this failed run with Codex CLI",
    });
    expect(button).toBeDisabled();
    expect(button).toHaveTextContent("Fixing failed run…");
  });
});
