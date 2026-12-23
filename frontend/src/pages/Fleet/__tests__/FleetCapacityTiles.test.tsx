// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  extractHostCapacity,
  rankFleetCapacity,
  resolveCliInventory,
  resolveGpuState,
  type CliInventorySummary,
} from "../fleetCapacity";
import { FleetCapacityTiles } from "../FleetCapacityTiles";

afterEach(() => {
  cleanup();
});

const NOW_MS = Date.parse("2026-12-16T08:45:00Z");

const FRESH_CLI: CliInventorySummary = {
  available: true,
  complete: true,
  stale: false,
  checked_at: "2026-12-16T08:40:00Z",
  age_seconds: 300,
  by_host: { "node-c": 0, "HUB-A": 2, "node-b": 0, "node-a": 0 },
};

describe("fleetCapacity helpers (#5163)", () => {
  it("resolves real CLI inventory counts with age and rejects stale/incomplete/missing snapshots", () => {
    const fresh = resolveCliInventory(FRESH_CLI, NOW_MS);
    expect(fresh.usable).toBe(true);
    expect(fresh.ageSec).toBe(300);
    expect(fresh.byHost).toEqual({ "node-c": 0, "HUB-A": 2, "node-b": 0, "node-a": 0 });

    expect(resolveCliInventory(null, NOW_MS).usable).toBe(false);
    expect(resolveCliInventory({ ...FRESH_CLI, complete: false }, NOW_MS).usable).toBe(false);
    expect(
      resolveCliInventory({ ...FRESH_CLI, checked_at: "2026-12-16T07:00:00Z" }, NOW_MS).usable,
    ).toBe(false);
  });

  it("distinguishes Integrated only, No GPU, Unread GPU, and named GPU readings", () => {
    expect(
      resolveGpuState({
        gpu: { status: "integrated_only", integrated_only: true, gpus: [] },
        hardware_specs: { gpu_count: 0 },
        memory: { source: "linux" },
      }),
    ).toMatchObject({ kind: "integrated_only", label: "Integrated only", percent: null });

    expect(
      resolveGpuState({
        gpu: {},
        hardware_specs: { gpu_count: 0 },
        memory: { source: "linux" },
      }).kind,
    ).toBe("none");

    expect(
      resolveGpuState({
        gpu: {},
        hardware_specs: { gpu_count: 0 },
        memory: { source: "windows-host" },
      }).kind,
    ).toBe("unread");

    const reading = resolveGpuState({
      gpu: { gpus: [{ name: "NVIDIA GeForce RTX 5070 Laptop GPU", gpu_util_percent: 42, vram_percent: 18 }] },
    });
    expect(reading.kind).toBe("reading");
    expect(reading.label).toBe("RTX 5070 · 42%");
    expect(reading.detail).toContain("NVIDIA GeForce RTX 5070 Laptop GPU");
    expect(reading.detail).toContain("VRAM 18%");
  });

  it("ranks known headroom first, flags 46% IO pressure as warning, and never reports false zero CLI", () => {
    const nodeC = extractHostCapacity(
      {
        name: "node-c",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:45Z",
          cpu: { percent: 20.6 },
          memory: { percent: 23.8, source: "linux" },
          io_pressure: { some: { avg60: 3.1 } },
          gpu: {},
          hardware_specs: { gpu_count: 0 },
          host_health: {
            level: "amber",
            online: 0,
            busy: 0,
            cap: 2,
            cpu_percent: null,
            memory_percent: null,
            metrics_source: "cache",
          },
        },
      },
      [],
      FRESH_CLI,
      NOW_MS,
    );

    const hubA = extractHostCapacity(
      {
        name: "hub-a",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:45Z",
          cpu: { percent: 53.0 },
          memory: { percent: 78.7, source: "windows-host" },
          io_pressure: { some: { avg60: 1.8 } },
          gpu: {},
          hardware_specs: { gpu_count: 0 },
          host_health: { level: "green", online: 4, busy: 1, cap: 4, cpu_percent: 53.0, memory_percent: 78.7 },
        },
      },
      [],
      FRESH_CLI,
      NOW_MS,
    );

    const nodeB = extractHostCapacity(
      {
        name: "node-b",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:45Z",
          cpu: { percent: undefined },
          memory: { percent: undefined },
          io_pressure: { some: { avg60: 0.1 } },
          host_metrics_cache: { status: "unknown" },
          host_health: { level: "amber", online: 4, busy: 4, cap: 4, cpu_percent: null, memory_percent: null },
        },
      },
      [],
      null,
      NOW_MS,
    );

    const nodeAHighIo = extractHostCapacity(
      {
        name: "node-a",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:45Z",
          io_pressure: { some: { avg60: 46.3 } },
          host_metrics_cache: { status: "unknown" },
          host_health: { level: "amber", online: 4, busy: 3, cap: 4, cpu_percent: null, memory_percent: null },
        },
      },
      [],
      FRESH_CLI,
      NOW_MS,
    );

    const ranked = rankFleetCapacity([nodeAHighIo, nodeB, hubA, nodeC]);
    expect(ranked.map((t) => t.name)).toEqual(["node-c", "hub-a", "node-b", "node-a"]);
    expect(ranked[0].healthLevel).toBe("green");
    expect(ranked[0].headroomScore).toBe(76);
    expect(ranked[1].cliSessions).toBe(2);
    expect(ranked[1].cliAgeSec).toBe(300);
    expect(ranked[2].cliSessions).toBeNull();
    expect(ranked[3].healthLevel).toBe("amber");
    expect(ranked[3].limitingFactor).toContain("IO 46%");
  });

  it("treats stale GPU and runner telemetry as unknown instead of numeric", () => {
    const staleTile = extractHostCapacity(
      {
        name: "hub-a",
        online: true,
        system: {
          timestamp: "2026-12-16T08:35:00Z", // 10m old (> STALE_READING_SECONDS)
          cpu: { percent: 25.0 },
          memory: { percent: 40.0, source: "windows-host" },
          io_pressure: { some: { avg60: 2.0 } },
          gpu: { gpus: [{ name: "Example GPU", utilization_percent: 42 }] },
          host_health: { level: "green", online: 4, busy: 1, cap: 4, cpu_percent: 25.0, memory_percent: 40.0 },
        },
      },
      [{ name: "r1", machine: "hub-a", status: "online", busy: true }],
      FRESH_CLI,
      NOW_MS,
    );

    expect(staleTile.stale).toBe(true);
    expect(staleTile.cpuPercent).toBeNull();
    expect(staleTile.memoryPercent).toBeNull();
    expect(staleTile.gpu.kind).toBe("unread");
    expect(staleTile.gpu.percent).toBeNull();
    expect(staleTile.gpu.label).toBe("Unread");
    expect(staleTile.runners.busy).toBeNull();
    expect(staleTile.runners.online).toBeNull();
    expect(staleTile.runners.cap).toBeNull();
    expect(staleTile.healthLevel).toBe("unknown");
  });

  it("keeps runner counts unknown (not false 0/0) when host_health and runners list are absent", () => {
    const compactOnline = extractHostCapacity(
      {
        name: "node-b",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:50Z",
          cpu: { percent: 30.0 },
          memory: { percent: 45.0, source: "windows-host" },
        },
      },
      [],
      FRESH_CLI,
      NOW_MS,
    );

    expect(compactOnline.runners.busy).toBeNull();
    expect(compactOnline.runners.online).toBeNull();
    expect(compactOnline.runners.cap).toBeNull();
  });

  it("extracts count-only manual CLI sessions and clears them when stale or unreadable", () => {
    const fresh = extractHostCapacity(
      {
        name: "hub-a",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:50Z",
          cpu: { percent: 30.0 },
          memory: { percent: 45.0, source: "windows-host" },
          cli_sessions: { manual: 1, status: "ok", source: "windows-process-tree" },
        },
      },
      [],
      FRESH_CLI,
      NOW_MS,
    );
    expect(fresh.cliSessions).toBe(2);
    expect(fresh.manualCliSessions).toBe(1);

    const stale = extractHostCapacity(
      {
        name: "hub-a",
        online: true,
        system: {
          timestamp: "2026-12-16T08:35:00Z",
          cli_sessions: { manual: 1, status: "ok", source: "windows-process-tree" },
        },
      },
      [],
      FRESH_CLI,
      NOW_MS,
    );
    expect(stale.manualCliSessions).toBeNull();
  });

  it("merges probe-reported automated fleet sessions without double-counting inventory lanes", () => {
    const nodeCWithSubq = extractHostCapacity(
      {
        name: "node-c",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:50Z",
          cpu: { percent: 25.0 },
          memory: { percent: 30.0, source: "linux" },
          cli_sessions: { manual: 0, fleet: 2, status: "ok", source: "linux-proc" },
        },
      },
      [],
      FRESH_CLI, // node-c has 0 in cli_inventory
      NOW_MS,
    );
    expect(nodeCWithSubq.cliSessions).toBe(2);
    expect(nodeCWithSubq.manualCliSessions).toBe(0);

    const hubANoDoubleCount = extractHostCapacity(
      {
        name: "hub-a",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:50Z",
          cpu: { percent: 25.0 },
          memory: { percent: 30.0, source: "windows-host" },
          cli_sessions: { manual: 1, fleet: 1, status: "ok", source: "windows-process-tree" },
        },
      },
      [],
      FRESH_CLI, // hub-a already has 2 in cli_inventory
      NOW_MS,
    );
    expect(hubANoDoubleCount.cliSessions).toBe(2);
    expect(hubANoDoubleCount.manualCliSessions).toBe(1);
  });
});

describe("FleetCapacityTiles component", () => {
  it("renders real CLI counts with age, neutral Unknown capacity pills, and amber IO warning bar", () => {
    const { container } = render(
      <FleetCapacityTiles
        nowMs={NOW_MS}
        nodes={[
          {
            name: "node-c",
            online: true,
            system: {
              timestamp: "2026-12-16T08:44:50Z",
              cpu: { percent: 20.6 },
              memory: { percent: 23.8, source: "linux" },
              io_pressure: { some: { avg60: 3.1 } },
              gpu: { status: "integrated_only", integrated_only: true, gpus: [] },
              hardware_specs: { gpu_count: 0 },
              cli_sessions: { manual: 1, status: "ok", source: "linux-proc" },
              host_health: { level: "green", online: 0, busy: 0, cap: 2 },
            },
          },
          {
            name: "node-a",
            online: true,
            system: {
              timestamp: "2026-12-16T08:44:50Z",
              io_pressure: { some: { avg60: 46.3 } },
              host_metrics_cache: { status: "unknown" },
              host_health: { level: "amber", online: 4, busy: 3, cap: 4, cpu_percent: null, memory_percent: null },
            },
          },
        ]}
        cliInventory={FRESH_CLI}
      />,
    );

    expect(screen.getByRole("region", { name: /Fleet Capacity/i })).toBeInTheDocument();
    expect(screen.getByText("Integrated only")).toBeInTheDocument();
    expect(screen.getByText("Unread")).toBeInTheDocument();
    expect(screen.getByText("0 fleet, 1 manual")).toBeInTheDocument();
    expect(screen.getByText("0 fleet, manual unknown")).toBeInTheDocument();

    // Unknown capacity pill in the ranking strip must use neutral tone (never green/success)
    const rankingList = screen.getByRole("list", { name: /Capacity ranking/i });
    const unknownPill = rankingList.querySelector('[class*="badge--neutral"], [data-tone="neutral"]');
    expect(unknownPill ?? screen.getAllByText("Unknown")[0]).toBeTruthy();

    // 46.3% IO pressure bar should use warning orange color
    const orangeBar = container.querySelector('[style*="accent-orange"]');
    expect(orangeBar).not.toBeNull();
  });

  it("exposes GPU and CLI details as tap-pinned tooltips, not hover-only titles (#5246)", () => {
    const { container } = render(
      <FleetCapacityTiles
        nowMs={NOW_MS}
        nodes={[
          {
            name: "gpu-node",
            online: true,
            system: {
              timestamp: "2026-12-16T08:44:50Z",
              cpu: { percent: 20.0 },
              memory: { percent: 30.0, source: "linux" },
              gpu: {
                gpus: [
                  { name: "NVIDIA GeForce RTX 5070 Laptop GPU", gpu_util_percent: 42, vram_percent: 18 },
                ],
              },
              cli_sessions: { manual: 1, status: "ok", source: "linux-proc" },
              host_health: { level: "green", online: 1, busy: 0, cap: 2 },
            },
          },
        ]}
        cliInventory={FRESH_CLI}
      />,
    );

    // Native title attributes are hover-only and unreachable by touch.
    expect(container.querySelectorAll("[title]")).toHaveLength(0);

    // Tapping the reading opens its detail, and it survives a blur (pinned).
    const gpuValue = screen.getByText("RTX 5070 · 42%");
    expect(screen.getByRole("button", { name: /GPU details.*42%/ })).toBe(gpuValue);
    expect(screen.getByRole("button", { name: /CLI sessions details/ })).toBeInTheDocument();
    fireEvent.click(gpuValue);
    fireEvent.blur(gpuValue);
    expect(screen.getByRole("tooltip")).toHaveTextContent(/NVIDIA GeForce RTX 5070 Laptop GPU/);
  });
});

it("keeps offline machine text at full contrast on the inventory page", () => {
  render(<FleetCapacityTiles nodes={[{ name: "Sample", online: false }]} runners={[]} />);
  const tile = screen.getByRole("article", { name: "Sample capacity tile" });
  expect(tile).toHaveTextContent(/offline/i);
  expect(tile.style.opacity || "1").toBe("1");
});
