// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import React from "react";
import { OperationsRunnerHoursSection } from "../OperationsRunnerHoursSection";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const SCHEDULE_DATA = {
  machine: "node-a",
  max_runners: 16,
  config_path: "/etc/runner-schedule.json",
  timers: {
    scheduler: "active (running)",
    cleanup: "active (waiting)",
  },
  state: {
    desired: 8,
    online: 8,
    busy: 2,
    idle: 6,
    offline: 0,
    timestamp: "2026-06-15T12:00:00Z",
  },
  schedule: {
    enabled: false,
    timezone: "Etc/UTC",
    default_count: 3,
    max_count: 7,
    schedules: [
      {
        name: "workday-core",
        days: ["mon", "tue", "wed", "thu", "fri"],
        start: "08:00",
        end: "18:00",
        runners: 5,
      },
    ],
  },
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("OperationsRunnerHoursSection", () => {
  it("renders section with id=runner-hours and displays runner hours stats and windows", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(SCHEDULE_DATA));

    render(<OperationsRunnerHoursSection />);

    expect(screen.getByRole("heading", { name: /Runner hours/i })).toBeInTheDocument();
    expect(await screen.findByText("workday-core")).toBeInTheDocument();
    expect(screen.getByText("08:00 - 18:00")).toBeInTheDocument();
    expect(screen.getByText("8 desired")).toBeInTheDocument();
    expect(screen.getByText("8 online")).toBeInTheDocument();
    expect(screen.getByText("2 busy")).toBeInTheDocument();
    expect(screen.getByText("/etc/runner-schedule.json")).toBeInTheDocument();
  });

  it("preserves the complete schedule and its windows when saving without applying", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((url, init) => {
      if (String(url) === "/api/fleet/schedule" && init?.method === "POST") {
        return Promise.resolve(jsonResponse({ ...SCHEDULE_DATA, saved: true }));
      }
      return Promise.resolve(jsonResponse(SCHEDULE_DATA));
    });

    render(<OperationsRunnerHoursSection />);

    const saveBtn = await screen.findByRole("button", { name: /Save Schedule/i });
    await waitFor(() => expect(saveBtn).not.toBeDisabled());
    fireEvent.click(saveBtn);

    await waitFor(() => {
      const post = fetchMock.mock.calls.find(([url, init]) =>
        String(url) === "/api/fleet/schedule" && init?.method === "POST",
      );
      expect(post).toBeDefined();
      const body = JSON.parse(String(post?.[1]?.body));
      expect(body).toEqual({ schedule: SCHEDULE_DATA.schedule, apply: false });
    });
  });

  it("uses the canonical apply field for Apply Now", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((url, init) => {
      if (String(url) === "/api/fleet/schedule" && init?.method === "POST") {
        return Promise.resolve(jsonResponse(SCHEDULE_DATA));
      }
      return Promise.resolve(jsonResponse(SCHEDULE_DATA));
    });

    render(<OperationsRunnerHoursSection />);
    const applyBtn = await screen.findByRole("button", { name: /Apply Now/i });
    await waitFor(() => expect(applyBtn).toBeEnabled());
    fireEvent.click(applyBtn);

    await waitFor(() => {
      const post = fetchMock.mock.calls.find(([url, init]) =>
        String(url) === "/api/fleet/schedule" && init?.method === "POST",
      );
      expect(post).toBeDefined();
      const body = JSON.parse(String(post?.[1]?.body));
      expect(body).toEqual({ schedule: SCHEDULE_DATA.schedule, apply: true });
    });
  });

  it("does not allow saving a partial initial schedule without its policy envelope", () => {
    render(
      <OperationsRunnerHoursSection
        initialData={{ schedule: { schedules: SCHEDULE_DATA.schedule.schedules } }}
      />,
    );

    expect(screen.getByRole("button", { name: /Save Schedule/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Apply Now/i })).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Complete runner schedule settings are required before saving.",
    );
  });

  it("uses updated complete policy and windows when initialData changes", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(SCHEDULE_DATA));
    const partialData = { schedule: { schedules: SCHEDULE_DATA.schedule.schedules } };
    const updatedData = {
      ...SCHEDULE_DATA,
      schedule: {
        ...SCHEDULE_DATA.schedule,
        enabled: true,
        timezone: "Europe/Berlin",
        default_count: 2,
        max_count: 6,
        schedules: [
          {
            ...SCHEDULE_DATA.schedule.schedules[0],
            name: "updated-window",
            start: "09:00",
            runners: 4,
          },
        ],
      },
    };
    const { rerender } = render(<OperationsRunnerHoursSection initialData={partialData} />);

    expect(screen.getByRole("button", { name: /Save Schedule/i })).toBeDisabled();
    rerender(<OperationsRunnerHoursSection initialData={updatedData} />);

    const saveBtn = screen.getByRole("button", { name: /Save Schedule/i });
    await waitFor(() => expect(saveBtn).toBeEnabled());
    fireEvent.click(saveBtn);

    await waitFor(() => {
      const post = fetchMock.mock.calls.find(([url, init]) =>
        String(url) === "/api/fleet/schedule" && init?.method === "POST",
      );
      expect(post).toBeDefined();
      expect(JSON.parse(String(post?.[1]?.body))).toEqual({
        schedule: updatedData.schedule,
        apply: false,
      });
    });
  });

  it("reports an empty sample to the page when a refresh fails after a good one", async () => {
    const shortSample = { ...SCHEDULE_DATA, state: { ...SCHEDULE_DATA.state, online: 6 } };
    let fail = false;
    vi.spyOn(globalThis, "fetch").mockImplementation(() =>
      fail
        ? Promise.resolve(jsonResponse({ detail: "schedule unavailable" }, 503))
        : Promise.resolve(jsonResponse(shortSample)),
    );
    const onDataChange = vi.fn();

    render(<OperationsRunnerHoursSection onDataChange={onDataChange} />);

    await waitFor(() => expect(onDataChange).toHaveBeenCalledWith(shortSample));
    expect(screen.getByText(/Below desired capacity/i)).toBeInTheDocument();

    fail = true;
    fireEvent.click(screen.getByRole("button", { name: /Refresh/i }));

    expect(await screen.findByText(/Failed to load runner hours: HTTP 503/i)).toBeInTheDocument();
    expect(onDataChange).toHaveBeenLastCalledWith({});
    expect(screen.queryByText(/Below desired capacity/i)).not.toBeInTheDocument();
    expect(screen.getByText("— online")).toBeInTheDocument();
  });

  it("shows an error banner with a Retry button when fetch fails", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("Schedule unavailable"));

    render(<OperationsRunnerHoursSection />);

    expect(await screen.findByText(/Failed to load runner hours: Schedule unavailable/i)).toBeInTheDocument();
    const retryBtn = screen.getByRole("button", { name: /Retry/i });
    expect(retryBtn).toBeInTheDocument();
  });
});
