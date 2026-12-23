// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FleetMachinesSection } from "../FleetMachinesSection";

afterEach(() => {
  cleanup();
});

const mockMachines = [
  {
    name: "node-a",
    online: true,
    dashboard_reachable: true,
    health: { runners_registered: 2 },
    system: {
      cpu: { percent: 18.5, percent_1m_avg: 15.2, count: 16 },
      memory: { percent: 45.0, used: 14400000000, total: 32000000000 },
      swap: { percent: 5.0 },
      storage: [
        { device: "/dev/nvme0n1p2", mountpoint: "/", percent: 62.0, total_bytes: 1000000000000, used_bytes: 620000000000 },
      ],
      os: { wsl_distro: "Ubuntu-24.04" },
    },
  },
  {
    name: "hub-a",
    online: false,
    dashboard_reachable: false,
    // Org-wide total, as returned by the real API on every node (see #1738).
    // The Runners cell must never fall back to this value.
    health: { runners_registered: 21 },
    offline_reason: "runner_service_offline",
    offline_detail: "No online runners or dashboard telemetry are visible.",
    system: {},
  },
];

const mockRunners = [
  { id: 1, name: "d-sorg-local-node-a-1", status: "online", busy: false, labels: ["self-hosted"], machine: "node-a" },
  { id: 2, name: "d-sorg-local-node-a-2", status: "online", busy: true, labels: ["self-hosted"], machine: "node-a" },
  { id: 3, name: "d-sorg-local-hub-a-1", status: "offline", busy: false, labels: [], machine: "hub-a" },
];

describe("FleetMachinesSection", () => {
  it("renders machines table with summary and status badges", () => {
    render(
      <FleetMachinesSection
        machines={mockMachines}
        runners={mockRunners}
        loading={false}
        error={null}
        onRetry={vi.fn()}
      />
    );

    expect(screen.getByRole("region", { name: /Fleet Machines/i })).toBeInTheDocument();
    expect(screen.getByText("node-a")).toBeInTheDocument();
    expect(screen.getByText("hub-a")).toBeInTheDocument();
  });

  it("expands machine telemetry on row click", () => {
    render(
      <FleetMachinesSection
        machines={mockMachines}
        runners={mockRunners}
        loading={false}
        error={null}
        onRetry={vi.fn()}
      />
    );

    const expandBtn = screen.getByRole("button", { name: /expand node-a telemetry/i });
    fireEvent.click(expandBtn);

    expect(screen.getByText(/Storage Devices/i)).toBeInTheDocument();
    expect(screen.getByText(/\/dev\/nvme0n1p2/i)).toBeInTheDocument();
  });

  it("routes row actions through Maintenance role (SC-E6)", () => {
    const onAskMaintenance = vi.fn();
    render(
      <FleetMachinesSection
        machines={mockMachines}
        runners={mockRunners}
        loading={false}
        error={null}
        onRetry={vi.fn()}
        onAskMaintenance={onAskMaintenance}
      />
    );

    const maintBtns = screen.getAllByRole("button", { name: /Ask Maintenance/i });
    expect(maintBtns.length).toBeGreaterThan(0);
    fireEvent.click(maintBtns[0]);

    expect(onAskMaintenance).toHaveBeenCalledWith("node-a", expect.any(String));
  });

  it("fails visibly with independent error state and retry CTA", () => {
    const onRetry = vi.fn();
    render(
      <FleetMachinesSection
        machines={[]}
        runners={[]}
        loading={false}
        error="Failed to fetch /api/fleet/nodes: HTTP 500"
        onRetry={onRetry}
      />
    );

    expect(screen.getByRole("alert")).toHaveTextContent(/Failed to fetch \/api\/fleet\/nodes: HTTP 500/);
    const retryBtn = screen.getByRole("button", { name: /Retry/i });
    fireEvent.click(retryBtn);
    expect(onRetry).toHaveBeenCalled();
  });

  it("triggers onMaintenanceAction when row action menu item is selected", () => {
    const onMaintenanceAction = vi.fn();
    render(
      <FleetMachinesSection
        machines={mockMachines}
        runners={mockRunners}
        loading={false}
        error={null}
        onRetry={vi.fn()}
        onMaintenanceAction={onMaintenanceAction}
      />
    );

    const actionTriggers = screen.getAllByRole("button", { name: /Actions/i });
    expect(actionTriggers.length).toBeGreaterThan(0);
    fireEvent.click(actionTriggers[0]);

    const compactDiskItem = screen.getByRole("menuitem", { name: "Compact disk" });
    fireEvent.click(compactDiskItem);

    expect(onMaintenanceAction).toHaveBeenCalledWith("node-a", "compact_disk", true);
  });

  it("groups runners by machine and shows the machine's own count, not the org-wide total", () => {
    render(
      <FleetMachinesSection
        machines={mockMachines}
        runners={mockRunners}
        loading={false}
        error={null}
        onRetry={vi.fn()}
      />
    );

    const controlTowerRow = screen.getByText("node-a").closest("tr");
    const deskComputerRow = screen.getByText("hub-a").closest("tr");
    expect(controlTowerRow).not.toBeNull();
    expect(deskComputerRow).not.toBeNull();

    // node-a: 2 runners bound, both online -> "2 / 2"
    expect(controlTowerRow!.querySelectorAll("td")[3].textContent).toBe("2 / 2");
    // hub-a: 1 runner bound, 0 online -> "0 / 1" (never the org-wide 21)
    expect(deskComputerRow!.querySelectorAll("td")[3].textContent).toBe("0 / 1");
  });

  it("renders io_pressure in the machine row summary and expanded telemetry details (#3555)", () => {
    const machinesWithIo = [
      {
        ...mockMachines[0],
        system: {
          ...mockMachines[0].system,
          io_pressure: {
            some: { avg10: 3.4, avg60: 2.1, avg300: 1.0, total: 9500 },
            full: { avg10: 1.2, avg60: 0.7, avg300: 0.3, total: 3100 },
          },
        },
      },
    ];

    render(
      <FleetMachinesSection
        machines={machinesWithIo}
        runners={mockRunners}
        loading={false}
        error={null}
        onRetry={vi.fn()}
      />
    );

    const nodeRow = screen.getByText("node-a").closest("tr");
    expect(nodeRow).not.toBeNull();
    expect(nodeRow!.querySelectorAll("td")[4].textContent).toContain("IO 1.2%");

    const expandBtn = screen.getByRole("button", { name: /expand node-a telemetry/i });
    fireEvent.click(expandBtn);

    expect(screen.getByTestId("io-pressure-node-a")).toHaveTextContent(
      "IO Pressure (PSI): full 1.2% · some 3.4%"
    );
  });
});


describe("Machine inventory", () => {
  it("labels the table, toggles details, and keeps measured zero distinct from missing", () => {
    render(<FleetMachinesSection nodes={[{ name: "A", online: true, system: {
      cpu: { percent: 0 }, memory: { percent: NaN }, storage: [{ device: "Disk A" }],
    } }]} />);
    const table = screen.getByRole("table", { name: "Machine inventory" });
    expect(table).toHaveTextContent("CPU 0% · RAM Unknown");
    const toggle = screen.getByRole("button", { name: "expand A telemetry" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Disk A: Unknown")).toBeVisible();
    expect(screen.queryByText(/Linux/)).not.toBeInTheDocument();
    fireEvent.click(toggle);
    expect(screen.queryByText("Disk A: Unknown")).not.toBeInTheDocument();
  });

  it("suppresses stale readings and never invents a reachable machine", () => {
    render(<FleetMachinesSection nodes={[
      { name: "Late", online: true, last_seen: new Date(Date.now() - 840000).toISOString(),
        system: { cpu: { percent: 80 }, io_pressure: 6 } },
      { name: "Missing", last_seen: "bad timestamp" },
    ]} />);
    expect(screen.getByText("Late").closest("tr")).toHaveTextContent("Stale");
    expect(screen.getByText("Missing").closest("tr")).toHaveTextContent("Unknown");
    expect(screen.queryByText(/Online$|80%|6.0%|Invalid Date/)).not.toBeInTheDocument();
  });
});

it("ages a quiet machine without waiting for another response", () => {
  vi.useFakeTimers();
  try {
    render(<FleetMachinesSection nodes={[{ name: "Quiet", online: true, last_seen: new Date().toISOString() }]} />);
    expect(screen.getByText("Online")).toBeVisible();
    act(() => vi.advanceTimersByTime(150000));
    expect(screen.getByText("Stale")).toBeVisible();
  } finally {
    vi.useRealTimers();
  }
});

it("distinguishes an unavailable pool from zero runners and keeps actions neutral", () => {
  render(<FleetMachinesSection nodes={[{ name: "Quiet", online: true }]} runnersUnavailable />);
  expect(screen.getByText("Quiet").closest("tr")!.cells[3]).toHaveTextContent("Unavailable");
  expect(screen.getByRole("button", { name: /Actions for machine/ }).style.background).toBe("");
});
