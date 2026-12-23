// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import React from "react";
import { OperationsStatusBanner } from "../OperationsStatusBanner";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("OperationsStatusBanner", () => {
  it("renders title, orientation subtitle, and all 5 section jump buttons", () => {
    render(<OperationsStatusBanner />);

    expect(screen.getByRole("heading", { name: /Fleet Operations/i })).toBeInTheDocument();
    expect(
      screen.getByText(/Deployment rollouts, Conductor admission, runner hours, scheduled workflows, and diagnostics/i),
    ).toBeInTheDocument();

    expect(screen.getByRole("button", { name: /Deploy & versions/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Admission \(Conductor\)/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Runner hours/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Scheduled workflows/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Diagnostics/i })).toBeInTheDocument();
  });

  it("fires onJumpToSection callback when a section jump button is clicked", () => {
    const onJumpToSection = vi.fn();
    render(<OperationsStatusBanner onJumpToSection={onJumpToSection} />);

    fireEvent.click(screen.getByRole("button", { name: /Admission \(Conductor\)/i }));
    expect(onJumpToSection).toHaveBeenCalledWith("admission");

    fireEvent.click(screen.getByRole("button", { name: /Runner hours/i }));
    expect(onJumpToSection).toHaveBeenCalledWith("runner-hours");

    fireEvent.click(screen.getByRole("button", { name: /Scheduled workflows/i }));
    expect(onJumpToSection).toHaveBeenCalledWith("scheduled-workflows");

    fireEvent.click(screen.getByRole("button", { name: /Diagnostics/i }));
    expect(onJumpToSection).toHaveBeenCalledWith("diagnostics");

    fireEvent.click(screen.getByRole("button", { name: /Deploy & versions/i }));
    expect(onJumpToSection).toHaveBeenCalledWith("deploy");
  });

  it("displays metric summary values when provided", () => {
    render(
      <OperationsStatusBanner
        deploySummary={{
          expectedVersion: "4.10.0",
          rolloutStatus: "steady",
          driftCount: 0,
        }}
        admissionSummary={{
          mode: "running",
          activeLeases: 4,
          workPlanned: 12,
        }}
        runnerHoursSummary={{
          desiredRunners: 8,
          onlineRunners: 8,
        }}
        scheduledWorkflowsSummary={{
          totalCount: 15,
        }}
        diagnosticsSummary={{
          gitDrift: false,
          memoryMb: 128,
        }}
      />,
    );

    expect(screen.getByText("4.10.0")).toBeInTheDocument();
    expect(screen.getByText("steady")).toBeInTheDocument();
    expect(screen.getByText("running")).toBeInTheDocument();
    expect(screen.getByText("8/8 online")).toBeInTheDocument();
    expect(screen.getByText("15 workflows")).toBeInTheDocument();
    expect(screen.getByText("128 MB")).toBeInTheDocument();
  });
});

it("counts only affected sections and keeps pauses separate", () => {
  const jump = vi.fn();
  const { rerender } = render(<OperationsStatusBanner onJumpToSection={jump}
    admissionSummary={{ mode: "paused" }} deploySummary={{ driftCount: 2 }}
    runnerHoursSummary={{ onlineRunners: 6, desiredRunners: 8 }} diagnosticsSummary={{ gitDrift: true }} />);
  expect(screen.getByRole("status")).toHaveTextContent("Attention 3");
  fireEvent.click(screen.getByRole("button", { name: /2 machines need review/ }));
  expect(jump).toHaveBeenCalledWith("deploy");
  fireEvent.click(screen.getByRole("button", { name: /2 runners short/ }));
  expect(jump).toHaveBeenCalledWith("runner-hours");
  rerender(<OperationsStatusBanner admissionSummary={{ mode: "paused" }} deploySummary={{ driftCount: 0 }}
    runnerHoursSummary={{ onlineRunners: 8, desiredRunners: 8 }} diagnosticsSummary={{ gitDrift: false }} />);
  expect(screen.getByRole("status")).toHaveTextContent("Attention 0");
  expect(screen.getByText("paused")).toBeVisible();
});

it("never fabricates a version, a zero or a healthy reading from missing samples", () => {
  render(<OperationsStatusBanner deploySummary={{}} diagnosticsSummary={{}} runnerHoursSummary={{}} />);
  expect(screen.getByRole("status")).toHaveTextContent("Attention unknown");
  expect(screen.queryByText(/v4.10|Healthy|0\/0 online/)).toBeNull();
});

it.each([NaN, Infinity, -1, 1.5, "2", "", null, [], {}])("rejects invalid attention counts: %j", value => {
  const count = value as number;
  render(<OperationsStatusBanner deploySummary={{ driftCount: count }} diagnosticsSummary={{ gitDrift: false }}
    runnerHoursSummary={{ onlineRunners: count, desiredRunners: 8 }} />);
  expect(screen.getByRole("status")).toHaveTextContent("Attention unknown");
  expect(screen.getByText("—/8 online")).toBeVisible();
});
