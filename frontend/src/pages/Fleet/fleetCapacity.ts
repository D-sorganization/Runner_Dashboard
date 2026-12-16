/**
 * Pure fleet capacity extraction, honest unknown-state handling, and room ranking (#5163).
 *
 * Live CLI session definition: activity sessions with status in
 * {"live", "idle", "blocked"} (matching backend/activity_sessions.py),
 * excluding stale/ended/uncaptured rows and excluding GitHub Actions runner jobs.
 */
import { canonicalMachineName, offlineReasonLabel } from "../../lib/fleetMachines";
import type { HostHealthGaugeData } from "../HostHealthGauge";
import type { IoPressureSnapshot, MachineNode } from "./FleetMachinesSection";

export interface ActivitySessionRow {
  source?: string;
  session_id?: string;
  node?: string;
  status?: string;
}

export interface RunnerRow {
  id: number;
  name: string;
  status: string;
  busy: boolean;
  machine?: string;
}

export type GpuTelemetryState =
  | { kind: "reading"; percent: number | null; label: string; detail: string }
  | { kind: "none"; percent: null; label: "No GPU"; detail: string }
  | { kind: "unread"; percent: null; label: "Unread"; detail: string };

export type CapacityHealthLevel = "green" | "amber" | "red" | "unknown" | "offline";

export interface HostCapacityTile {
  name: string;
  online: boolean;
  stale: boolean;
  readingAgeSec: number | null;
  healthLevel: CapacityHealthLevel;
  cpuPercent: number | null;
  memoryPercent: number | null;
  ioPressurePercent: number | null;
  gpu: GpuTelemetryState;
  cliSessions: number | null;
  runners: {
    busy: number | null;
    online: number | null;
    cap: number | null;
  };
  headroomScore: number | null;
  limitingFactor: string;
  hostHealth: HostHealthGaugeData | null;
}

const LIVE_CLI_STATUSES = new Set(["live", "idle", "blocked"]);
const EXCLUDED_CLI_SOURCES = new Set(["runner", "github_runner", "actions_runner"]);
const STALE_READING_SECONDS = 120;

function finiteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function displayHostName(raw: string): string {
  const canonical = canonicalMachineName(raw);
  return canonical.replace(/-Runner$/i, "");
}

export function countLiveCliSessionsByHost(
  sessions: readonly ActivitySessionRow[],
): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const row of sessions) {
    if (!row || typeof row !== "object") continue;
    const status = String(row.status || "").toLowerCase();
    if (!LIVE_CLI_STATUSES.has(status)) continue;
    const source = String(row.source || "").toLowerCase();
    if (EXCLUDED_CLI_SOURCES.has(source)) continue;
    const rawNode = String(row.node || "").trim();
    if (!rawNode) continue;
    const host = displayHostName(rawNode);
    counts[host] = (counts[host] || 0) + 1;
  }
  return counts;
}

export function resolveGpuState(system: Record<string, unknown> | undefined): GpuTelemetryState {
  if (!system || typeof system !== "object") {
    return { kind: "unread", percent: null, label: "Unread", detail: "Host telemetry unavailable" };
  }
  const gpu = system.gpu as Record<string, unknown> | undefined;
  const gpus = Array.isArray(gpu?.gpus) ? (gpu.gpus as Array<Record<string, unknown>>) : [];
  if (gpus.length > 0) {
    const utils = gpus
      .map((g) => finiteNumber(g.utilization_percent ?? g.utilization ?? g.load_percent))
      .filter((v): v is number => v !== null);
    const maxUtil = utils.length > 0 ? Math.max(...utils) : null;
    const names = gpus
      .map((g) => String(g.name || g.model || "GPU").trim())
      .filter(Boolean)
      .join(", ");
    return {
      kind: "reading",
      percent: maxUtil,
      label: maxUtil !== null ? `${Math.round(maxUtil)}%` : `${gpus.length} GPU`,
      detail: names || `${gpus.length} GPU detected`,
    };
  }

  const hw = system.hardware_specs as Record<string, unknown> | undefined;
  const mem = system.memory as Record<string, unknown> | undefined;
  const gpuCount = finiteNumber(hw?.gpu_count);
  const explicitNone = gpu?.status === "none" || gpu?.detected === false;
  const nativeLinuxNoGpu = gpuCount === 0 && mem?.source === "linux";

  if (explicitNone || nativeLinuxNoGpu) {
    return {
      kind: "none",
      percent: null,
      label: "No GPU",
      detail: "No GPU hardware detected on host",
    };
  }

  return {
    kind: "unread",
    percent: null,
    label: "Unread",
    detail: "GPU telemetry not probed on this host",
  };
}

function extractIoPressure(io: IoPressureSnapshot | number | null | undefined): number | null {
  if (typeof io === "number" && Number.isFinite(io)) return io;
  if (!io || typeof io !== "object") return null;
  return (
    finiteNumber(io.some?.avg60) ??
    finiteNumber(io.some?.avg10) ??
    finiteNumber(io.full?.avg60) ??
    finiteNumber(io.full?.avg10)
  );
}

function computeReadingAgeSeconds(
  timestamp: unknown,
  lastSeen: unknown,
  nowMs: number,
): number | null {
  const raw = typeof timestamp === "string" && timestamp ? timestamp : typeof lastSeen === "string" ? lastSeen : null;
  if (!raw) return null;
  const parsed = Date.parse(raw);
  if (!Number.isFinite(parsed)) return null;
  return Math.max(0, Math.round((nowMs - parsed) / 1000));
}

export function formatReadingAge(ageSec: number | null, online: boolean): string {
  if (!online) return "Offline";
  if (ageSec === null) return "Age unknown";
  if (ageSec < 60) return `${ageSec}s ago`;
  const mins = Math.floor(ageSec / 60);
  if (mins < 60) return `${mins}m ago`;
  return `${Math.floor(mins / 60)}h ago`;
}

export function extractHostCapacity(
  node: MachineNode & { system?: Record<string, unknown> },
  runners: readonly RunnerRow[],
  cliSessionsByHost: Record<string, number>,
  cliSessionsAvailable: boolean,
  nowMs: number = Date.now(),
): HostCapacityTile {
  const name = displayHostName(node.name);
  const sys = (node.system && typeof node.system === "object"
    ? node.system
    : {}) as Record<string, unknown>;
  const online = node.online !== false && sys.status !== "offline" && sys.offline !== true;
  const readingAgeSec = computeReadingAgeSeconds(sys.timestamp, node.last_seen, nowMs);
  const stale = online && readingAgeSec !== null && readingAgeSec > STALE_READING_SECONDS;

  const hostHealth = (sys.host_health && typeof sys.host_health === "object"
    ? sys.host_health
    : null) as (HostHealthGaugeData & { cpu_percent?: number | null; memory_percent?: number | null }) | null;

  const hmc = sys.host_metrics_cache as Record<string, unknown> | undefined;
  const memObj = sys.memory as Record<string, unknown> | undefined;
  const cpuObj = sys.cpu as Record<string, unknown> | undefined;
  const isNativeLinux = memObj?.source === "linux";
  const wslCacheMissing =
    !isNativeLinux &&
    hmc?.status === "unknown" &&
    hostHealth?.cpu_percent == null &&
    hostHealth?.memory_percent == null;

  const trustLoad = online && !stale && !wslCacheMissing;
  const cpuPercent = trustLoad
    ? (finiteNumber(hostHealth?.cpu_percent) ??
      finiteNumber(cpuObj?.percent_1m_avg) ??
      finiteNumber(cpuObj?.percent))
    : null;
  const memoryPercent = trustLoad
    ? (finiteNumber(hostHealth?.memory_percent) ?? finiteNumber(memObj?.percent))
    : null;
  const ioPressurePercent = online && !stale ? extractIoPressure(sys.io_pressure as IoPressureSnapshot | number | null) : null;
  const gpu = online
    ? resolveGpuState(sys)
    : { kind: "unread" as const, percent: null, label: "Unread" as const, detail: "Host offline" };

  const hostRunners = runners.filter((r) => canonicalMachineName(r.machine || "") === name);
  const runnerCapObj = sys.runner_capacity as Record<string, unknown> | undefined;
  const busyRunners =
    finiteNumber(hostHealth?.busy) ??
    (hostRunners.length > 0 ? hostRunners.filter((r) => r.status === "online" && r.busy).length : online ? 0 : null);
  const onlineRunners =
    finiteNumber(hostHealth?.online) ??
    (hostRunners.length > 0 ? hostRunners.filter((r) => r.status === "online").length : online ? 0 : null);
  const capRunners =
    finiteNumber(hostHealth?.cap) ??
    finiteNumber(runnerCapObj?.max_runners) ??
    (hostRunners.length > 0 ? hostRunners.length : null);

  const cliSessions = online && cliSessionsAvailable ? (cliSessionsByHost[name] ?? 0) : null;

  let healthLevel: CapacityHealthLevel;
  if (!online) {
    healthLevel = "offline";
  } else if (stale) {
    healthLevel = "unknown";
  } else if (hostHealth?.level === "green" || hostHealth?.level === "amber" || hostHealth?.level === "red") {
    healthLevel = hostHealth.level;
  } else if (cpuPercent === null && memoryPercent === null) {
    healthLevel = "unknown";
  } else {
    const peak = Math.max(cpuPercent ?? 0, memoryPercent ?? 0);
    healthLevel = peak >= 90 ? "red" : peak >= 75 ? "amber" : "green";
  }

  let headroomScore: number | null = null;
  let limitingFactor = "Unknown";

  if (!online) {
    limitingFactor = node.offline_reason ? offlineReasonLabel(node.offline_reason) : "Offline";
  } else if (stale) {
    limitingFactor = "Telemetry stale";
  } else if (cpuPercent === null || memoryPercent === null) {
    const missingLabel =
      cpuPercent === null && memoryPercent === null
        ? "CPU/RAM unknown"
        : cpuPercent === null
          ? "CPU unknown"
          : "Memory unknown";
    limitingFactor =
      ioPressurePercent !== null && ioPressurePercent >= 25
        ? `IO ${Math.round(ioPressurePercent)}% · ${missingLabel}`
        : missingLabel;
  } else {
    const constraints: Array<{ load: number; label: string }> = [];
    if (memoryPercent !== null) {
      constraints.push({ load: memoryPercent, label: `Memory ${Math.round(memoryPercent)}%` });
    }
    if (cpuPercent !== null) {
      constraints.push({ load: cpuPercent, label: `CPU ${Math.round(cpuPercent)}%` });
    }
    if (ioPressurePercent !== null) {
      constraints.push({ load: ioPressurePercent, label: `IO ${Math.round(ioPressurePercent)}%` });
    }
    if (gpu.kind === "reading" && gpu.percent !== null) {
      constraints.push({ load: gpu.percent, label: `GPU ${Math.round(gpu.percent)}%` });
    }
    if (busyRunners !== null && capRunners !== null && capRunners > 0 && (onlineRunners ?? 0) > 0) {
      const runnerPct = (busyRunners / capRunners) * 100;
      constraints.push({
        load: runnerPct,
        label: `Runners ${busyRunners}/${capRunners} busy`,
      });
    }
    constraints.sort((a, b) => b.load - a.load);
    const worst = constraints[0];
    if (worst) {
      headroomScore = Math.max(0, Math.min(100, Math.round(100 - worst.load)));
      limitingFactor = worst.label;
    }
  }

  return {
    name,
    online,
    stale,
    readingAgeSec,
    healthLevel,
    cpuPercent,
    memoryPercent,
    ioPressurePercent,
    gpu,
    cliSessions,
    runners: {
      busy: busyRunners,
      online: onlineRunners,
      cap: capRunners,
    },
    headroomScore,
    limitingFactor,
    hostHealth,
  };
}

export function rankFleetCapacity(tiles: readonly HostCapacityTile[]): HostCapacityTile[] {
  return [...tiles].sort((a, b) => {
    const rankGroup = (t: HostCapacityTile) => {
      if (!t.online) return 2;
      if (t.headroomScore === null) return 1;
      return 0;
    };
    const ga = rankGroup(a);
    const gb = rankGroup(b);
    if (ga !== gb) return ga - gb;
    if (ga === 0 && a.headroomScore !== null && b.headroomScore !== null && a.headroomScore !== b.headroomScore) {
      return b.headroomScore - a.headroomScore;
    }
    if (ga === 1) {
      const ioA = a.ioPressurePercent ?? 1000;
      const ioB = b.ioPressurePercent ?? 1000;
      if (ioA !== ioB) return ioA - ioB;
    }
    return a.name.localeCompare(b.name);
  });
}
