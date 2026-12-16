// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  countLiveCliSessionsByHost,
  extractHostCapacity,
  rankFleetCapacity,
  resolveGpuState,
} from "../fleetCapacity";
import { FleetCapacityTiles } from "../FleetCapacityTiles";

afterEach(() => {
  cleanup();
});

const NOW_MS = Date.parse("2026-12-16T08:45:00Z");

describe("fleetCapacity helpers (#5163)", () => {
  it("counts only live/idle/blocked CLI sessions and ignores stale/ended/runner entries", () => {
    const counts = countLiveCliSessionsByHost([
      { source: "staff_run", node: "DeskComputer", status: "stale" },
      { source: "staff_run", node: "DeskComputer", status: "ended" },
      { source: "checkin", node: "DeskComputer", status: "live" },
      { source: "coordination", node: "DeskComputer", status: "idle" },
      { source: "recorder", node: "Brick", status: "blocked" },
      { source: "github_runner", node: "DeskComputer", status: "live" },
    ]);
    expect(counts).toEqual({ DeskComputer: 2, Brick: 1 });
  });

  it("distinguishes No GPU (native Linux with gpu_count=0) from Unread GPU (WSL2/empty)", () => {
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
      gpu: { gpus: [{ name: "RTX 4090", utilization_percent: 42 }] },
    });
    expect(reading.kind).toBe("reading");
    expect(reading.label).toBe("42%");
  });

  it("ranks known headroom first, never ranks unknown or offline hosts as free capacity", () => {
    const brick = extractHostCapacity(
      {
        name: "Brick",
        online: true,
        system: {
          timestamp: "2026-12-16T08:44:45Z",
          cpu: { percent: 20.6 },
          memory: { percent: 23.8, source: "linux" },
          io_pressure: { some: { avg60: 3.1 } },
          gpu: {},
          hardware_specs: { gpu_count: 0 },
          host_health: { level: "green", online: 0, busy: 0, cap: 2 },
        },
      },
      [],
      { Brick: 0 },
      true,
      NOW_MS,
    );

    const desk = extractHostCapacity(
      {
        name: "DeskComputer",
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
      { DeskComputer: 5 },
      true,
      NOW_MS,
    );

    const oglaptop = extractHostCapacity(
      {
        name: "OGLaptop",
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
      {},
      true,
      NOW_MS,
    );

    const offlineHost = extractHostCapacity(
      {
        name: "ControlTower",
        online: false,
        offline_reason: "timeout",
        system: { status: "offline" },
      },
      [],
      {},
      true,
      NOW_MS,
    );

    const ranked = rankFleetCapacity([offlineHost, oglaptop, desk, brick]);
    expect(ranked.map((t) => t.name)).toEqual(["Brick", "DeskComputer", "OGLaptop", "ControlTower"]);
    expect(ranked[0].headroomScore).toBe(76);
    expect(ranked[0].limitingFactor).toBe("Memory 24%");
    expect(ranked[1].headroomScore).toBe(21);
    expect(ranked[1].limitingFactor).toBe("Memory 79%");
    expect(ranked[2].headroomScore).toBeNull();
    expect(ranked[2].cpuPercent).toBeNull();
    expect(ranked[2].limitingFactor).toBe("CPU/RAM unknown");
    expect(ranked[3].headroomScore).toBeNull();
    expect(ranked[3].healthLevel).toBe("offline");
  });
});

describe("FleetCapacityTiles component", () => {
  it("renders capacity strip and per-host tiles with honest Unknown/No GPU/Unread labels", () => {
    render(
      <FleetCapacityTiles
        nowMs={NOW_MS}
        nodes={[
          {
            name: "Brick",
            online: true,
            system: {
              timestamp: "2026-12-16T08:44:50Z",
              cpu: { percent: 20.6 },
              memory: { percent: 23.8, source: "linux" },
              io_pressure: { some: { avg60: 3.1 } },
              gpu: {},
              hardware_specs: { gpu_count: 0 },
              host_health: { level: "green", online: 0, busy: 0, cap: 2 },
            },
          },
          {
            name: "OGLaptop",
            online: true,
            system: {
              timestamp: "2026-12-16T08:44:50Z",
              host_metrics_cache: { status: "unknown" },
              host_health: { level: "amber", online: 4, busy: 4, cap: 4, cpu_percent: null, memory_percent: null },
            },
          },
        ]}
        activitySessions={[{ source: "checkin", node: "Brick", status: "live" }]}
      />,
    );

    expect(screen.getByRole("region", { name: /Fleet Capacity/i })).toBeInTheDocument();
    expect(screen.getByRole("list", { name: /Capacity ranking/i })).toBeInTheDocument();
    expect(screen.getByText("No GPU")).toBeInTheDocument();
    expect(screen.getByText("Unread")).toBeInTheDocument();
    expect(screen.getByText("1 live")).toBeInTheDocument();
    expect(screen.getAllByText("Unknown").length).toBeGreaterThan(0);
  });
});
