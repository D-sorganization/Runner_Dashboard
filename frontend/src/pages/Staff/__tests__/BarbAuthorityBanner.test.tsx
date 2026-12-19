// @vitest-environment jsdom
/**
 * BarbAuthorityBanner.test.tsx — banner visibility driven by Barb status
 * (#5172, slice 2709; RM#2818 / ADR 0008). Read-only: no promotion controls.
 */
import "@testing-library/jest-dom/vitest";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { BarbAuthorityBanner } from "../BarbAuthorityBanner";
import type { BarbStatusData } from "../useBarbStatus";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

afterEach(() => {
  cleanup();
});

function status(overrides: Partial<BarbStatusData> = {}): BarbStatusData {
  return {
    role: "primary",
    degraded: false,
    fenced: false,
    rpo_scope: null,
    ...overrides,
  };
}

describe("BarbAuthorityBanner (#5172)", () => {
  it("is hidden when healthy and when status is null", () => {
    const { unmount } = render(<BarbAuthorityBanner status={status()} />);
    expect(screen.queryByRole("alert")).toBeNull();
    unmount();
    render(<BarbAuthorityBanner status={null} />);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("is hidden when role is unset and healthy", () => {
    render(
      <BarbAuthorityBanner
        status={status({ role: "unset", degraded: false, fenced: false })}
      />,
    );
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("is shown when degraded", () => {
    render(<BarbAuthorityBanner status={status({ degraded: true })} />);
    expect(screen.getByRole("alert")).toHaveTextContent(/degraded/i);
  });

  it("is shown when fenced", () => {
    render(<BarbAuthorityBanner status={status({ fenced: true })} />);
    expect(screen.getByRole("alert")).toHaveTextContent(/fenced/i);
  });

  it("is shown for a replica without a synchronous standby", () => {
    render(
      <BarbAuthorityBanner
        status={status({
          role: "replica",
          rpo_scope: { synchronous_standby: false },
        })}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(/synchronous standby/i);
  });

  it("is hidden for a replica with a synchronous standby", () => {
    render(
      <BarbAuthorityBanner
        status={status({
          role: "replica",
          rpo_scope: { synchronous_standby: true },
        })}
      />,
    );
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("offers no interactive failover or promotion controls", () => {
    render(<BarbAuthorityBanner status={status({ degraded: true })} />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("applies barb-authority-banner class backed by token-based CSS", () => {
    render(<BarbAuthorityBanner status={status({ degraded: true })} />);
    expect(screen.getByRole("alert")).toHaveClass("barb-authority-banner");

    const cssPath = path.join(__dirname, "../BarbAuthorityBanner.css");
    const css = fs.readFileSync(cssPath, "utf8");
    expect(css).toMatch(/\.barb-authority-banner\b/);
    expect(css).toMatch(/var\(--status-warning-bg\)/);
  });

  it("wraps long unbroken error tokens within the banner at narrow widths", () => {
    const cssPath = path.join(__dirname, "../BarbAuthorityBanner.css");
    const css = fs.readFileSync(cssPath, "utf8");
    expect(css).toMatch(/overflow-wrap:\s*anywhere/);
  });

  it("is shown with unavailable message when status is null and error is set", () => {
    render(
      <BarbAuthorityBanner
        status={null}
        error="Barb status request failed (503)"
      />,
    );
    const alert = screen.getByRole("alert");
    expect(alert).toHaveClass("barb-authority-banner");
    expect(alert).toHaveTextContent(/unavailable/i);
    expect(alert).toHaveTextContent(/503/);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it.each([null, undefined, "", "   ", true as unknown as string])(
    "stays hidden when status is null and error is blank or non-string (%s)",
    (error) => {
      render(<BarbAuthorityBanner status={null} error={error} />);
      expect(screen.queryByRole("alert")).toBeNull();
    },
  );
});
