// Keep the Ask action outside the scroll area so it cannot cover the last card (#3751).
import React from "react";
import { describe, it, expect, afterEach, vi } from "vitest";
import "@testing-library/jest-dom/vitest";
import { render, screen, cleanup } from "@testing-library/react";
import { MobileShell } from "../MobileShell";

const breakpointMock = vi.hoisted(() => ({ value: "md" }));

vi.mock("../../hooks/useBreakpoint", () => ({
  useBreakpoint: () => breakpointMock.value,
}));

afterEach(() => {
  cleanup();
});

describe("MobileShell — content FAB clearance (#3751)", () => {
  it("keeps Ask in the header and clear of the content (queue)", () => {
    render(
      <MobileShell currentTab="queue" onTabChange={vi.fn()}>
        <div>Queue page</div>
      </MobileShell>,
    );
    expect(screen.getByRole("banner")).toContainElement(screen.getByTestId("ask-fab"));
    expect(screen.getByRole("main")).not.toContainElement(screen.getByTestId("ask-fab"));
  });

  it("keeps Ask in the header and clear of the content (overview/Fleet)", () => {
    render(
      <MobileShell currentTab="overview" onTabChange={vi.fn()}>
        <div>Fleet page</div>
      </MobileShell>,
    );
    expect(screen.getByRole("banner")).toContainElement(screen.getByTestId("ask-fab"));
    expect(screen.getByRole("main")).not.toContainElement(screen.getByTestId("ask-fab"));
  });

  it("omits FAB clearance on a tab with no FAB (staff)", () => {
    render(
      <MobileShell currentTab="staff" onTabChange={vi.fn()}>
        <div>Staff page</div>
      </MobileShell>,
    );
    expect(screen.queryByTestId("ask-fab")).not.toBeInTheDocument();
  });
});
