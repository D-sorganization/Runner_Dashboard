// @vitest-environment jsdom
// One import block from @testing-library/react: a duplicated `within` binding fails transform (#5675 review).
import "@testing-library/jest-dom/vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { OVERVIEW_REQUEST_TIMEOUT_MS, OverviewPage } from "../OverviewPage";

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
    case "/api/coordination/host-lanes":
      return {
        hosts: [
          {
            host: "hub-a",
            online: true,
            stale: false,
            _sampled_at: "2026-12-22T09:55:04Z",
            sample_label: "Last sampled 2026-12-22T09:55:04Z",
            repos: [
              {
                repo: "Runner_Dashboard",
                lanes: [
                  {
                    session: "claude-rd-1",
                    agent: "claude",
                    provider: "anthropic",
                    machine: "hub-a",
                    source: "hub",
                    status: "running",
                    issue: 5217,
                    branch: "hitman/ud-5217",
                    target: "Closes #5217",
                    repo: "Runner_Dashboard",
                    prs: [
                      {
                        number: 5227,
                        title: "feat(fleet-home): serve host rows",
                        url: "https://github.com/D-sorganization/Runner_Dashboard/pull/5227",
                        draft: false,
                        head_ref: "hitman/ud-5217",
                      },
                    ],
                  },
                ],
                prs: [],
              },
            ],
          },
        ],
        unattributed: { repos: [] },
        prs_available: true,
        warnings: [],
        generated_at: "2026-12-22T10:00:00Z",
      };
    case "/api/usage":
      return {
        observed_scope: { source: "staff-run-ledger", machine: "hub-a", since: "2026-12-25T00:00:00Z" },
        providers: [
          {
            provider: "claude", label: "Claude Code", billing: "subscription",
            observed: { runs: 4, input_tokens: 12000, output_tokens: 3400, wall_seconds: 185 },
            used_percent: 42, limit_label: "100% of 5-hour window",
            resets_at: "2026-12-25T15:00:00Z", reset_label: "2026-12-25T15:00:00Z", limit_source: "claude-plan",
          },
          {
            provider: "codex", label: "Codex", billing: "subscription",
            observed: { runs: 2, input_tokens: 8000, output_tokens: 1500, wall_seconds: 90 },
            used_percent: null, limit_label: "Unknown", resets_at: null, reset_label: "Unknown", limit_source: null,
          },
        ],
      };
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

  it("keeps the runner and queue readouts when /api/fleet/nodes is refused (#5297)", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/fleet/nodes") {
        return Promise.resolve(new Response("Unauthorized", { status: 401 }));
      }
      if (url === "/api/stats") {
        return Promise.resolve(
          jsonResponse({ queued: 14, runs_completed: 4, runs_success: 3, success_rate: 75 }),
        );
      }
      return Promise.resolve(jsonResponse(endpointPayload(url)));
    });

    renderOverview();

    // A refused source is named instead of leaving the page on "Checking fleet…".
    expect(
      await screen.findByText(/Fleet status unknown — \/api\/fleet\/nodes HTTP 401/),
    ).toBeInTheDocument();
    expect(screen.queryByText("Checking fleet…")).not.toBeInTheDocument();

    // The cards whose own sources answered keep their real values.
    expect(screen.getByRole("link", { name: /Action queue 14 queued/i })).toBeInTheDocument();
    expect(screen.getAllByRole("definition").map((dd) => dd.textContent)).toEqual([
      "2",
      "1",
      "0",
      "1",
      "14",
      "75%",
    ]);
  });

  it("turns a stalled source into a named timeout instead of checking forever (#5297)", async () => {
    vi.useFakeTimers();
    try {
      vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
        const url = String(input);
        if (url === "/api/fleet/nodes") {
          return new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(new DOMException("The operation was aborted.", "AbortError")),
            );
          });
        }
        return Promise.resolve(jsonResponse(endpointPayload(url)));
      });

      renderOverview();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(OVERVIEW_REQUEST_TIMEOUT_MS + 1);
      });

      const banner = within(screen.getByRole("region", { name: "Fleet status" }));
      expect(
        banner.getByText(/\/api\/fleet\/nodes timed out after \d+ ms/),
      ).toBeInTheDocument();
      expect(screen.queryByText("Checking fleet…")).not.toBeInTheDocument();
      // Stats and runners answered, so their cards are not blanked by the stall.
      expect(screen.getByRole("link", { name: /Action queue 2 queued/i })).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["/api/runners", ["—", "—", "—", "—", "2", "75%"]],
    ["/api/stats", ["2", "1", "0", "1", "—", "—"]],
  ])(
    "blanks only the readouts of %s when its refresh fails after a success (#5297)",
    async (failingUrl, expected) => {
      let failing = false;
      vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
        const url = String(input);
        if (url === "/api/fleet/nodes" || (failing && url === failingUrl)) {
          return Promise.resolve(new Response("Server error", { status: 500 }));
        }
        return Promise.resolve(jsonResponse(endpointPayload(url)));
      });
      const readouts = () => screen.getAllByRole("definition").map((dd) => dd.textContent);

      renderOverview();
      await waitFor(() => expect(readouts()).toEqual(["2", "1", "0", "1", "2", "75%"]));

      failing = true;
      fireEvent.click(await screen.findByRole("button", { name: "Retry Check" }));

      await waitFor(() => expect(readouts()).toEqual(expected));
    },
  );

  describe("Retry Check with overlapping requests (#5222)", () => {
    async function retryWithUsagePending(attempts = 1) {
      const requests: { signal: RequestInit["signal"]; answer: (response: Response) => void }[] = [];
      let audits = 0;
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
        const url = String(input);
        if (url === "/api/runner-routing-audit" && audits++ < attempts) {
          return jsonResponse({}, { status: 503 });
        }
        if (url === "/api/usage") {
          // Allow replies even after cancellation to exercise the state guards.
          return new Promise<Response>((answer) => requests.push({ signal: init?.signal, answer }));
        }
        if (url.startsWith("/api/events")) return jsonResponse({ events: [] });
        return jsonResponse(endpointPayload(url));
      });

      const { unmount } = renderOverview();
      for (let i = 0; i < attempts; i++) {
        fireEvent.click(await screen.findByRole("button", { name: "Retry Check" }));
      }
      expect(requests).toHaveLength(attempts + 1);
      return { requests, unmount };
    }

    it.each([200, 503])("ignores a late HTTP %i after the retry succeeds", async (status) => {
      const { requests: [original, retry] } = await retryWithUsagePending();
      await act(async () => retry.answer(jsonResponse(endpointPayload("/api/usage"))));
      const stale = { providers: [{ provider: "codex", used_percent: 83, limit_label: "Weekly" }] };
      await act(async () => original.answer(jsonResponse(stale, { status })));

      const row = screen.getByTestId("provider-usage-row-codex");
      expect(row).toHaveTextContent("Limit: Unknown");
      expect(within(row).queryByRole("progressbar")).not.toBeInTheDocument();
      expect(screen.queryByText(/Failed to load provider usage/)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Retry Check" })).not.toBeInTheDocument();
    });

    it("keeps the retry pending when the original finishes first", async () => {
      const { requests: [original, retry] } = await retryWithUsagePending();
      await act(async () => original.answer(jsonResponse({ providers: [] })));
      expect(screen.getByText("Loading provider usage…")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: /#5227/ })).toBeInTheDocument();

      await act(async () => retry.answer(jsonResponse({}, { status: 502 })));
      expect(screen.queryByText("Loading provider usage…")).not.toBeInTheDocument();
      expect(screen.getByText(/Failed to load provider usage: .*HTTP 502/)).toBeInTheDocument();
    });

    it("cancels each superseded request and the active retry on unmount", async () => {
      const { requests, unmount } = await retryWithUsagePending(2);
      expect(requests.map((r) => r.signal?.aborted)).toEqual([true, true, false]);
      unmount();
      expect(requests[2].signal?.aborted).toBe(true);
    });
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
      vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
        const url = String(input);
        if (url === "/api/runner-routing-audit") {
          // Answers late relative to the core sample, but inside the #5297 deadline.
          return new Promise<Response>((resolve) =>
            setTimeout(
              () =>
                resolve(
                  jsonResponse({ violations: [], last_checked: "2026-12-21T10:05:00Z" }),
                ),
              5_000,
            ),
          );
        }
        return Promise.resolve(jsonResponse(endpointPayload(url)));
      });

      renderOverview();
      await screen.findByRole("button", { name: "expand node-a telemetry" });

      await act(() => vi.advanceTimersByTimeAsync(90_000));
      expect(screen.getByText("Fleet Stale")).toBeInTheDocument();

      // The late diagnostic landed without refreshing core freshness.
      expect(screen.getByText(/Last checked:/)).toBeInTheDocument();
      expect(screen.getByText("Fleet Stale")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("renders Fleet Home host > repo > lane > PR rows from /api/coordination/host-lanes (#5217)", async () => {
    mockOverviewFetch();
    // The lanes region is mounted before its source answers, so a row read that
    // runs the moment the region appears can still see the pending state.
    // Answer this one source a tick later to pin that ordering.
    const immediate = vi.mocked(globalThis.fetch).getMockImplementation()!;
    vi.mocked(globalThis.fetch).mockImplementation((input, init) => {
      if (String(input) === "/api/coordination/host-lanes") {
        const body = endpointPayload("/api/coordination/host-lanes");
        return new Promise<Response>((resolve) =>
          setTimeout(() => resolve(jsonResponse(body)), 25),
        );
      }
      return immediate(input, init);
    });

    renderOverview();

    const hostLanes = await screen.findByRole("region", { name: "Fleet Host Lanes" });
    expect(await within(hostLanes).findByText("hub-a")).toBeInTheDocument();
    expect(screen.getByText("Last sampled 2026-12-22T09:55:04Z")).toBeInTheDocument();
    const prLink = screen.getByRole("link", { name: /#5227/ });
    expect(prLink).toHaveAttribute(
      "href",
      "https://github.com/D-sorganization/Runner_Dashboard/pull/5227",
    );
    expect(screen.getByText("Unattributed")).toBeInTheDocument();
  });

  it("holds only the lanes panel pending while the host-lanes source stalls (#5217)", async () => {
    let releaseLanes!: (value: Response) => void;
    const lanesStalled = new Promise<Response>((resolve) => {
      releaseLanes = resolve;
    });
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/coordination/host-lanes") return lanesStalled;
      return Promise.resolve(jsonResponse(endpointPayload(url)));
    });

    renderOverview();

    // Other sections answer from their own sources while the lanes call is outstanding.
    expect(
      await screen.findByRole("button", { name: "expand node-a telemetry" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Loading host lanes…/)).toBeInTheDocument();

    // When the stalled source lands, its rows replace the pending state.
    releaseLanes(jsonResponse(endpointPayload("/api/coordination/host-lanes")));
    expect(
      await within(screen.getByRole("region", { name: "Fleet Host Lanes" })).findByText("hub-a"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Loading host lanes…/)).not.toBeInTheDocument();
  });

  it("renders Fleet Home provider usage rows with unknown limits labelled from /api/usage (#5222)", async () => {
    mockOverviewFetch();

    renderOverview();

    const region = await screen.findByRole("region", { name: "Provider Usage" });
    // The region shell renders before /api/usage resolves (see the stalled-usage
    // case below), so await the row itself rather than assuming it is present.
    expect(await within(region).findByText("Claude Code")).toBeInTheDocument();
    expect(within(region).getByText("42%")).toBeInTheDocument();
    expect(within(region).getByText("Codex")).toBeInTheDocument();
    expect(within(region).getByText(/Limit: Unknown/)).toBeInTheDocument();
  });

  it("holds only the provider usage panel pending while /api/usage stalls (#5222)", async () => {
    let releaseUsage!: (value: Response) => void;
    const usageStalled = new Promise<Response>((resolve) => {
      releaseUsage = resolve;
    });
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/usage") return usageStalled;
      return Promise.resolve(jsonResponse(endpointPayload(url)));
    });

    renderOverview();

    // Other sections render from their own sources while /api/usage is outstanding.
    expect(
      await screen.findByRole("button", { name: "expand node-a telemetry" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Loading provider usage…/)).toBeInTheDocument();

    // When /api/usage answers, its provider rows replace the pending state.
    releaseUsage(jsonResponse(endpointPayload("/api/usage")));
    expect(await screen.findByText("Claude Code")).toBeInTheDocument();
    expect(screen.queryByText(/Loading provider usage…/)).not.toBeInTheDocument();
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


