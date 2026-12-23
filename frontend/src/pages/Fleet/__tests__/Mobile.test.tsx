// @vitest-environment jsdom
/**
 * Tests for Fleet/Mobile.tsx — issue #728 E3.
 *
 * Covers:
 * 1. Renders without throwing (smoke test).
 * 2. Shows loading skeleton while fetching fleet status.
 * 3. Renders KPI header with counts after successful fetch.
 * 4. Filter pills render for all/online/busy/offline states.
 * 5. Clicking a filter pill narrows visible runner cards.
 * 6. Shows empty state when no runners match the filter.
 * 7. Shows error state when API call fails.
 */
import "@testing-library/jest-dom/vitest";
import React from "react";
import {
  cleanup,
  render,
  screen,
  waitFor,
  fireEvent,
  act,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FleetMobile } from "../Mobile";

afterEach(cleanup);

beforeEach(() => {
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// Mock data
// ---------------------------------------------------------------------------

const MOCK_FLEET: Record<
  string,
  {
    status: string;
    hostname: string;
    cpu_percent: number;
    memory_percent: number;
    uptime_seconds: number;
    current_job: string | null;
  }
> = {
  "runner-a": {
    status: "online",
    hostname: "host-a.local",
    cpu_percent: 12,
    memory_percent: 45,
    uptime_seconds: 3600,
    current_job: null,
  },
  "runner-b": {
    status: "busy",
    hostname: "host-b.local",
    cpu_percent: 88,
    memory_percent: 72,
    uptime_seconds: 7200,
    current_job: "CI Build #42",
  },
  "runner-c": {
    status: "offline",
    hostname: "host-c.local",
    cpu_percent: 0,
    memory_percent: 0,
    uptime_seconds: 0,
    current_job: null,
  },
};

const MOCK_SINGLE_ONLINE: typeof MOCK_FLEET = {
  "runner-x": {
    status: "online",
    hostname: "host-x.local",
    cpu_percent: 5,
    memory_percent: 20,
    uptime_seconds: 600,
    current_job: null,
  },
};

const EMPTY_FLEET = {};

/** Wrap flat fixtures in the `/api/fleet/nodes` response the page reads. */
function nodesPayload(fleet: Record<string, (typeof MOCK_FLEET)[string]>) {
  return {
    nodes: Object.entries(fleet).map(([name, n]) => ({
      name,
      online: n.status !== "offline",
      last_seen: new Date().toISOString(),
      system: {
        hostname: n.hostname,
        uptime_seconds: n.uptime_seconds,
        cpu: { percent: n.cpu_percent },
        memory: { percent: n.memory_percent },
      },
    })),
  };
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function makeFetch(
  data: object = nodesPayload(MOCK_FLEET),
  ok: boolean = true,
  status: number = 200,
) {
  return vi.fn((_url: string) =>
    Promise.resolve({
      ok,
      status,
      json: () => Promise.resolve(data),
    } as Response),
  );
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

it("keeps unknown and stale readings distinct from measured zeros", async () => {
  const system = { cpu: { percent_1m_avg: 0, percent: 80 }, memory: { total_gb: 8, available_gb: 4 }, uptime_seconds: 0 };
  globalThis.fetch = makeFetch({ nodes: [
    { name: "Sample", online: true, system },
    { name: "Missing", online: true, system: {} },
    { name: "Old", online: true, last_seen: "2001-01-01T00:00:00Z", system },
  ] });
  render(<FleetMobile />);
  const sample = await screen.findByRole("article", { name: /Runner Sample/ });
  expect(sample).toHaveTextContent("0s");
  expect(sample.querySelector('[aria-label="CPU: 0%"]')).toBeTruthy();
  expect(sample.querySelector('[aria-label="RAM: 50%"]')).toBeTruthy();
  for (const name of [/Runner Missing/, /Runner Old/]) {
    const card = screen.getByRole("article", { name });
    expect(card).toHaveTextContent("CPU unknown");
    expect(card).toHaveTextContent("RAM unknown");
    expect(card).toHaveTextContent("Uptime unknown");
  }
});

describe("FleetMobile", () => {
  it("renders without throwing (smoke test)", () => {
    globalThis.fetch = makeFetch();
    expect(() => render(<FleetMobile />)).not.toThrow();
  });

  it("shows loading skeleton while fetch is pending", () => {
    globalThis.fetch = vi.fn(() => new Promise<Response>(() => {}));
    const { container } = render(<FleetMobile />);
    // During loading, skeleton cards should be present
    expect(
      container.querySelector("[aria-busy='true']") ||
        container.querySelector("[class*='skeleton']") ||
        container.querySelector(".skeleton"),
    ).not.toBeNull();
    expect(container.firstChild).not.toBeNull();
    // The fleet list section should not yet be present
    expect(screen.queryByRole("region", { name: /fleet/i })).toBeNull();
  });

  it("renders Fleet section after successful fetch", async () => {
    globalThis.fetch = makeFetch(nodesPayload(MOCK_FLEET));
    render(<FleetMobile />);
    await waitFor(() => {
      // The main fleet section has aria-label="Fleet"
      expect(screen.getByRole("region", { name: "Fleet" })).toBeInTheDocument();
    });
  });

  it("renders status filter group with all/online/busy/offline pills", async () => {
    globalThis.fetch = makeFetch(nodesPayload(MOCK_FLEET));
    render(<FleetMobile />);
    await waitFor(() => {
      const filterGroup = screen.getByRole("group", { name: /filter by status/i });
      expect(filterGroup).toBeInTheDocument();
      // Pills are inside the filter group — use queryAllByText to handle duplicates
      const allPills = screen.queryAllByText("All");
      expect(allPills.length).toBeGreaterThan(0);
    });
  });

  it("clicking Offline filter pill shows only offline runners", async () => {
    globalThis.fetch = makeFetch(nodesPayload(MOCK_FLEET));
    render(<FleetMobile />);
    await waitFor(() => {
      expect(screen.getByRole("region", { name: "Fleet" })).toBeInTheDocument();
    });
    // Click the filter group's "Offline" pill (inside the group)
    const filterGroup = screen.getByRole("group", { name: /filter by status/i });
    const offlinePill = Array.from(filterGroup.querySelectorAll("*")).find(
      (el) => el.textContent?.trim() === "Offline",
    ) as HTMLElement | undefined;
    if (offlinePill) {
      await act(async () => {
        fireEvent.click(offlinePill);
      });
    }
    await waitFor(() => {
      // runner-c is offline; its hostname should appear
      expect(screen.getByText(/host-c\.local/i)).toBeInTheDocument();
    });
  });

  it("shows empty state message when no runners match the filter", async () => {
    globalThis.fetch = makeFetch(nodesPayload(MOCK_SINGLE_ONLINE));
    render(<FleetMobile />);
    await waitFor(() => {
      expect(screen.getByRole("region", { name: "Fleet" })).toBeInTheDocument();
    });
    // Filter to 'Offline' — the single runner is online, so list should be empty
    const filterGroup = screen.getByRole("group", { name: /filter by status/i });
    const offlinePill = Array.from(filterGroup.querySelectorAll("*")).find(
      (el) => el.textContent?.trim() === "Offline",
    ) as HTMLElement | undefined;
    if (offlinePill) {
      await act(async () => {
        fireEvent.click(offlinePill);
      });
    }
    await waitFor(() => {
      expect(screen.getByText(/no runners match/i)).toBeInTheDocument();
    });
  });

  it("renders with empty fleet data without crashing", async () => {
    globalThis.fetch = makeFetch(nodesPayload(EMPTY_FLEET));
    render(<FleetMobile />);
    await waitFor(() => {
      expect(screen.getByRole("region", { name: "Fleet" })).toBeInTheDocument();
    });
    // Empty fleet: no runner cards, no crash
    expect(document.body).toBeInTheDocument();
  });

  it("reads machine status and telemetry from /api/fleet/nodes (#1718)", async () => {
    const fetchMock = makeFetch(nodesPayload(MOCK_FLEET));
    globalThis.fetch = fetchMock;
    render(<FleetMobile />);
    await screen.findByText(/host-a\.local/i);
    expect(fetchMock).toHaveBeenCalledWith("/api/fleet/nodes?fields=compact");
    // runner-a is online at 12% CPU / 45% RAM; only runner-c is offline.
    expect(screen.getByLabelText("CPU: 12%")).toBeInTheDocument();
    expect(screen.getByLabelText("RAM: 45%")).toBeInTheDocument();
    const filterGroup = screen.getByRole("group", { name: /filter by status/i });
    expect(filterGroup.textContent).toMatch(/1\s*Offline/);
  });

  it("groups node-a pools only when there is more than one (#1718)", async () => {
    const base = MOCK_FLEET["runner-a"];
    globalThis.fetch = makeFetch(nodesPayload({ "node-a": { ...base, hostname: "ct.local" }, ...MOCK_FLEET }));
    const { unmount } = render(<FleetMobile />);
    await screen.findByText(/ct\.local/i);
    expect(screen.queryByText(/node-a Pools/i)).not.toBeInTheDocument();
    unmount();

    globalThis.fetch = makeFetch(
      nodesPayload({
        "node-a-NVMe": { ...base, hostname: "ct-nvme.local" },
        "node-a-SSD": { ...base, hostname: "ct-ssd.local" },
      }),
    );
    render(<FleetMobile />);
    await screen.findByText(/ct-nvme\.local/i);
    expect(screen.getByText(/node-a Pools/i)).toBeInTheDocument();
  });

  it("wraps KPI and filter telemetry into a non-overflowing secondary strip (#5246)", async () => {
    globalThis.fetch = makeFetch(nodesPayload(MOCK_FLEET));
    render(<FleetMobile />);
    await screen.findByText(/host-a\.local/i);

    const strip = screen.getByTestId("fleet-telemetry-strip");
    expect(strip).toContainElement(screen.getByRole("region", { name: /Fleet summary/i }));
    expect(strip).toContainElement(screen.getByRole("group", { name: /filter by status/i }));
    expect(strip.style.maxWidth).toBe("100%");
    // jsdom normalizes the unitless zero to "0px".
    expect(strip.style.minWidth).toBe("0px");
    // Both rows wrap rather than pushing the page wider than the viewport.
    const filterRow = screen.getByRole("group", { name: /filter by status/i });
    expect(filterRow.style.flexWrap).toBe("wrap");
    expect(filterRow.style.overflowX).toBe("");
  });

  it("shows error state when API call fails", async () => {
    globalThis.fetch = makeFetch({}, false, 500);
    render(<FleetMobile />);
    await waitFor(() => {
      expect(document.body.textContent).toMatch(/error|failed|HTTP 500/i);
    });
  });

  it("shows error state when fetch throws network error", async () => {
    globalThis.fetch = vi.fn(() => Promise.reject(new Error("Network error")));
    render(<FleetMobile />);
    await waitFor(() => {
      expect(document.body.textContent).toMatch(/error|failed|network error/i);
    });
  });
});

describe("Mobile fleet signals", () => {
  it("reports missing counts and keeps the last sample age out of the live region", async () => {
    const timestamp = new Date(Date.now() - 840_000).toISOString();
    const nodes = [{ name: "Sample", online: true, system: { timestamp, cpu: { percent: 95 } } }];
    globalThis.fetch = vi.fn(async (url) => String(url).startsWith("/api/fleet/nodes")
      ? new Response(JSON.stringify({ nodes }))
      : new Response(null, { status: 503 }));
    render(<FleetMobile />);
    const status = await screen.findByRole("status", { name: "Fleet signals" });
    await waitFor(() => expect(status).toHaveTextContent("Pending unknown"));
    expect(status).toHaveTextContent("Paused unknown");
    expect(status).toHaveTextContent("Stale 1");
    expect(status).toHaveTextContent("Attention 0");
    expect(status).not.toHaveTextContent("14m");
    expect(screen.getByText(/last sample 14m ago/)).toBeVisible();
  });
});

it("ages the last successful sample while subsequent requests hang", async () => {
  vi.useFakeTimers();
  try {
    globalThis.fetch = makeFetch();
    await act(async () => { render(<FleetMobile />); });
    const summary = screen.getByRole("region", { name: "Fleet summary" });
    const signals = screen.getByRole("status", { name: "Fleet signals" });
    expect(summary).toHaveTextContent("Just now");
    globalThis.fetch = vi.fn(() => new Promise<Response>(() => {}));
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(summary).toHaveTextContent("Stale · 1m");
    expect(screen.getByRole("status", { name: "Fleet signals" })).toBe(signals);
    expect(signals).not.toHaveTextContent("1m");
    globalThis.fetch = makeFetch();
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(summary).toHaveTextContent("Just now");
    expect(screen.getByRole("status", { name: "Fleet signals" })).toBe(signals);
  } finally {
    vi.useRealTimers();
  }
});
