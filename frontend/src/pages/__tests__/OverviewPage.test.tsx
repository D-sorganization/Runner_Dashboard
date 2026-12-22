// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { OverviewPage } from "../OverviewPage";

vi.mock("../Events", () => ({
  OverviewEventSection: () => <div data-testid="overview-events" />,
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function jsonResponse(body: unknown, init?: ResponseInit): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
    ...init,
  });
}

function endpointPayload(url: string): unknown {
  switch (url) {
    case "/api/stats":
      return {
        queued: 2,
        in_progress: 1,
        org_open_prs: 5,
        org_open_issues: 8,
        runs_completed: 4,
        runs_success: 3,
        success_rate: 75,
      };
    case "/api/runners":
      return {
        runners: [
          {
            id: 1,
            name: "d-sorg-local-node-a-1",
            status: "online",
            busy: false,
            labels: ["self-hosted"],
          },
          {
            id: 2,
            name: "d-sorg-local-hub-a-1",
            status: "offline",
            busy: false,
            labels: [],
          },
        ],
      };
    case "/api/runs?per_page=30":
      return { runs: [] };
    case "/api/system":
      return { disk: { free_gb: 100 } };
    case "/api/queue":
      return { queued_count: 2, in_progress_count: 1 };
    case "/api/fleet/nodes":
      return {
        nodes: [
          {
            name: "node-a",
            online: true,
            dashboard_reachable: true,
            health: { runners_registered: 1 },
            system: {},
          },
        ],
      };
    case "/api/watchdog":
      return { status: "healthy", summary: "ok" };
    case "/api/deployment":
      return {
        git_branch: "main",
        git_sha: "abcdef1234567", // pragma: allowlist secret
        deployed_at: "2026-06-15T00:00:00Z",
      };
    case "/api/runner-routing-audit":
      return { violations: [] };
    case "/api/github/status":
      return { status: "ok" };
    case "/api/deployment/git-drift":
      return { is_drifted: false };
    default:
      throw new Error("unexpected GET " + url);
  }
}

function mockOverviewFetch() {
  return vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    if (url === "/api/fleet/control/all-up") {
      expect(init?.method).toBe("POST");
      return Promise.resolve(jsonResponse({ ok: true }));
    }
    if (url.includes("/api/runners/") && url.endsWith("/stop")) {
      expect(init?.method).toBe("POST");
      return Promise.resolve(jsonResponse({ ok: true }));
    }
    return Promise.resolve(jsonResponse(endpointPayload(url)));
  });
}


function LocationProbe() {
  const loc = useLocation();
  return (
    <>
      <span data-testid="pathname">{loc.pathname}</span>
      <span data-testid="hash">{loc.hash}</span>
    </>
  );
}

function renderOverview() {
  return render(
    <MemoryRouter initialEntries={["/"]}>
      <LocationProbe />
      <Routes>
        <Route path="/" element={<OverviewPage />} />
        <Route path="/fleet/:tabId" element={<OverviewPage />} />
        <Route path="/t/:tabId" element={<OverviewPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("OverviewPage", () => {
  it("loads the native overview data and composes overview-only sections", async () => {
    const fetchMock = mockOverviewFetch();

    renderOverview();

    expect(await screen.findByRole("region", { name: "Fleet status" })).toBeInTheDocument();
    expect(screen.getByTestId("overview-events")).toBeInTheDocument();
    // #1747: the hard-coded "Fair Sharing & Active Leases" design preview is not fleet data.
    expect(screen.queryByText(/Fair Sharing & Active Leases/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Relinquish Runner/)).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/runners",
      expect.objectContaining({ headers: expect.any(Headers) }),
    );
  });

  it("routes overview actions through the shell URL contract", async () => {
    mockOverviewFetch();

    renderOverview();

    await screen.findByRole("region", { name: "Fleet status" });
    fireEvent.click(screen.getByRole("button", { name: "Deployment state" }));

    expect(screen.getByTestId("pathname")).toHaveTextContent(
      "/fleet/operations",
    );
    expect(screen.getByTestId("hash")).toHaveTextContent("#deploy");
  });

  it("dispatches fleet and runner actions through native handlers", async () => {
    const fetchMock = mockOverviewFetch();

    renderOverview();

    await screen.findByRole("region", { name: "Fleet status" });
    const startAll = screen.getByRole("button", { name: /Start All/ });
    await waitFor(() => expect(startAll).not.toBeDisabled());
    fireEvent.click(startAll);
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/fleet/control/all-up",
        expect.objectContaining({ method: "POST" }),
      ),
    );

    const stopRunner = screen.getByRole("button", { name: /Stop runner/i });
    await waitFor(() => expect(stopRunner).not.toBeDisabled());
    fireEvent.click(stopRunner);
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/runners/1/stop",
        expect.objectContaining({ method: "POST" }),
      ),
    );
  });

  it("never displays green or nominal state before data has been fetched successfully (delayed mock)", async () => {
    // Hang fetch so it stays pending
    vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));

    renderOverview();

    expect(screen.getByRole("region", { name: "Fleet status" })).toBeInTheDocument();
    expect(screen.getByText("Fleet Unknown")).toBeInTheDocument();
    expect(screen.getByText("Checking fleet…")).toBeInTheDocument();
    expect(screen.queryByText("All systems nominal")).not.toBeInTheDocument();
    expect(screen.queryByText("Fleet Operational")).not.toBeInTheDocument();
  });

  it("names the failing source and reports unknown status when /api/runners fails", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/runners") {
        return Promise.resolve(new Response("Internal Server Error", { status: 500 }));
      }
      return Promise.resolve(jsonResponse(endpointPayload(url)));
    });

    renderOverview();

    await waitFor(() => {
      expect(screen.getByText(/Fleet status unknown — \/api\/runners HTTP 500/)).toBeInTheDocument();
    });
    expect(screen.getByText("Fleet Unknown")).toBeInTheDocument();
    expect(screen.queryByText("All systems nominal")).not.toBeInTheDocument();
    expect(screen.queryByText("Fleet Operational")).not.toBeInTheDocument();
  });

  it("renders every source that answered while one diagnostic call is stalled (#5216)", async () => {
    // Issue #5216 acceptance: one pending diagnostic must not hold the shared
    // loading state. Host rows and run links render from the sources that
    // answered, and the delayed panel reports its own last-sample time.
    let releaseAudit!: (value: Response) => void;
    const auditStalled = new Promise<Response>((resolve) => {
      releaseAudit = resolve;
    });

    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/runner-routing-audit") {
        return auditStalled;
      }
      if (url === "/api/runs?per_page=30") {
        return Promise.resolve(
          jsonResponse({
            runs: [
              {
                id: 771,
                run_number: 771,
                workflow_name: "ci-spec-check",
                html_url: "https://github.com/D-sorganization/Runner_Dashboard/actions/runs/771",
                runner_name: "d-sorg-local-node-a-1",
                status: "in_progress",
              },
            ],
          }),
        );
      }
      return Promise.resolve(jsonResponse(endpointPayload(url)));
    });

    renderOverview();

    // Host rows still render while the audit call is outstanding.
    expect(
      await screen.findByRole("button", { name: "expand node-a telemetry" }),
    ).toBeInTheDocument();

    // The PR/run link works while one diagnostic is stalled.
    expect(screen.getByRole("link", { name: /Run #771/ })).toHaveAttribute(
      "href",
      "https://github.com/D-sorganization/Runner_Dashboard/actions/runs/771",
    );

    // The banner shows real KPI values instead of bare dashes.
    expect(screen.queryByText("Fleet Unknown")).not.toBeInTheDocument();
    expect(screen.getByText("75%")).toBeInTheDocument();

    // Only the delayed panel is pending; other sections are not held hostage.
    expect(screen.getByText("Checking alerts and hosted-runner usage…")).toBeInTheDocument();
    expect(screen.queryByText("Loading machine telemetry…")).not.toBeInTheDocument();
    expect(screen.queryByText("Loading runners…")).not.toBeInTheDocument();

    // When the delayed diagnostic lands, that panel shows its last-sample time.
    releaseAudit(jsonResponse({ violations: [], last_checked: "2026-12-21T10:05:00Z" }));
    expect(await screen.findByText(/Last checked:/)).toBeInTheDocument();
  });

  it("keeps stale core data stale when a late diagnostic answers (#5216)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let releaseAudit!: (value: Response) => void;
      const auditStalled = new Promise<Response>((resolve) => {
        releaseAudit = resolve;
      });
      vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
        const url = String(input);
        if (url === "/api/runner-routing-audit") return auditStalled;
        return Promise.resolve(jsonResponse(endpointPayload(url)));
      });

      renderOverview();
      await screen.findByRole("button", { name: "expand node-a telemetry" });

      await act(() => vi.advanceTimersByTimeAsync(90_000));
      expect(screen.getByText("Fleet Stale")).toBeInTheDocument();

      releaseAudit(jsonResponse({ violations: [], last_checked: "2026-12-21T10:05:00Z" }));
      expect(await screen.findByText(/Last checked:/)).toBeInTheDocument();
      expect(screen.getByText("Fleet Stale")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("ignores callbacks from a superseded refresh (#5216)", async () => {
    let rejectAudit!: (reason: Error) => void;
    const oldAudit = new Promise<Response>((_resolve, reject) => {
      rejectAudit = reject;
    });
    let runnersCalls = 0;
    let auditCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/runners" && ++runnersCalls === 1) {
        return Promise.reject(new Error("boom"));
      }
      if (url === "/api/runner-routing-audit" && ++auditCalls === 1) return oldAudit;
      return Promise.resolve(jsonResponse(endpointPayload(url)));
    });

    renderOverview();
    fireEvent.click(await screen.findByRole("button", { name: "Retry Check" }));
    await waitFor(() =>
      expect(screen.queryByText(/Fleet status unknown/)).not.toBeInTheDocument(),
    );

    await act(async () => rejectAudit(new Error("late audit failure")));
    expect(screen.queryByText(/Fleet status unknown/)).not.toBeInTheDocument();
    expect(screen.queryByText(/late audit failure/)).not.toBeInTheDocument();
  });

  it("keeps a known failure until that source answers again (#5216)", async () => {
    let runnersCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/fleet/control/all-up") {
        return Promise.resolve(jsonResponse({ ok: true }));
      }
      if (url === "/api/runners") {
        runnersCalls += 1;
        if (runnersCalls === 2) return Promise.reject(new Error("boom"));
        if (runnersCalls > 2) return new Promise<Response>(() => {});
      }
      return Promise.resolve(jsonResponse(endpointPayload(url)));
    });

    renderOverview();
    const startAll = screen.getByRole("button", { name: /Start All/ });
    await waitFor(() => expect(startAll).not.toBeDisabled());
    fireEvent.click(startAll);
    fireEvent.click(await screen.findByRole("button", { name: "Retry Check" }));
    await waitFor(() => expect(runnersCalls).toBe(3));

    expect(screen.getByText(/Fleet status unknown — \/api\/runners: boom/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry Check" })).toBeInTheDocument();
    expect(screen.queryByText("Fleet Operational")).not.toBeInTheDocument();
    expect(screen.queryByText("Fleet Degraded")).not.toBeInTheDocument();
  });

  it("opens Maintenance action modal with dry-run on 'Take offline', executes upon approval, and verifies (SC-E6)", async () => {
    const fetchMock = mockOverviewFetch();

    renderOverview();

    await screen.findByRole("region", { name: "Fleet status" });

    // Open row actions menu for runner
    const runnerActionsBtn = await screen.findByRole("button", {
      name: "Actions for runner d-sorg-local-node-a-1",
    });
    fireEvent.click(runnerActionsBtn);

    // Click "Take offline"
    const takeOfflineItem = screen.getByRole("menuitem", { name: "Take offline" });
    fireEvent.click(takeOfflineItem);

    // Modal opens showing Maintenance action and dry-run preview
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText(/maintenance action: take offline/i)).toBeInTheDocument();
    expect(screen.getByTestId("dry-run-preview")).toBeInTheDocument();
    expect(screen.getByText(/routed via barb to maintenance/i)).toBeInTheDocument();

    // Click Approve
    const approveBtn = screen.getByRole("button", { name: /approve/i });
    fireEvent.click(approveBtn);

    // Verifies execution
    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        expect.stringContaining("/api/runners/d-sorg-local-node-a-1/stop"),
        expect.objectContaining({ method: "POST" }),
      );
    });

    await waitFor(() => {
      expect(
        screen.getByText(/verified: Runner 'd-sorg-local-node-a-1' verified stopped/i),
      ).toBeInTheDocument();
    });
  });
});


