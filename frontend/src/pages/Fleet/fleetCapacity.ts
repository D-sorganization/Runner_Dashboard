/**
 * Pure fleet capacity extraction, honest unknown-state handling, and room ranking (#5163).
 *
 * Live CLI sessions come from the fleet CLI inventory snapshot (`cli_inventory` on
 * `/api/fleet/nodes`), showing the snapshot age and degrading to Unknown when missing,
 * incomplete, or stale — never reporting a false zero.
 */
import {
  IO_WARN_THRESHOLD, IO_DANGER_THRESHOLD, LOAD_WARNING, LOAD_DANGER,
  STALE_READING_SECONDS, STALE_CLI_INVENTORY_SECONDS,
} from "../../design/capacityThresholds";
import { canonicalMachineName, offlineReasonLabel } from "../../lib/fleetMachines";
import type { HostHealthGaugeData } from "../HostHealthGauge";
import type { IoPressureSnapshot, MachineNode } from "./FleetMachinesSection";

export interface CliInventorySummary {
  available?: boolean;
  complete?: boolean;
  stale?: boolean;
  checked_at?: string | null;
  age_seconds?: number | null;
  by_host?: Record<string, number>;
  host_caps?: Record<string, number>;
  reason?: string | null;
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
  | { kind: "integrated_only"; percent: null; label: "Integrated only"; detail: string }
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
  manualCliSessions: number | null;
  cliAgeSec: number | null;
  cliDetail: string;
  runners: {
    busy: number | null;
    online: number | null;
    cap: number | null;
  };
  headroomScore: number | null;
  limitingFactor: string;
  hostHealth: HostHealthGaugeData | null;
}

export { IO_WARN_THRESHOLD, IO_DANGER_THRESHOLD };

function finiteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function displayHostName(raw: string): string {
  const canonical = canonicalMachineName(raw);
  return canonical.replace(/-Runner$/i, "");
}

export function resolveCliInventory(
  cliInventory: CliInventorySummary | null | undefined,
  nowMs: number = Date.now(),
): {
  usable: boolean;
  ageSec: number | null;
  byHost: Record<string, number>;
  detail: string;
} {
  if (!cliInventory || cliInventory.available === false) {
    return { usable: false, ageSec: null, byHost: {}, detail: "CLI inventory unavailable" };
  }
  const parsedChecked =
    typeof cliInventory.checked_at === "string" && cliInventory.checked_at
      ? Date.parse(cliInventory.checked_at)
      : Number.NaN;
  const ageSec = Number.isFinite(parsedChecked)
    ? Math.max(0, Math.round((nowMs - parsedChecked) / 1000))
    : finiteNumber(cliInventory.age_seconds);

  if (cliInventory.complete !== true) {
    return { usable: false, ageSec, byHost: {}, detail: "CLI inventory incomplete" };
  }
  const isStale =
    cliInventory.stale === true || ageSec === null || ageSec > STALE_CLI_INVENTORY_SECONDS;
  if (isStale) {
    return {
      usable: false,
      ageSec,
      byHost: {},
      detail: ageSec !== null ? `CLI inventory stale (${formatAgeShort(ageSec)})` : "CLI inventory stale",
    };
  }
  const byHost: Record<string, number> = {};
  if (cliInventory.by_host && typeof cliInventory.by_host === "object") {
    for (const [rawHost, rawCount] of Object.entries(cliInventory.by_host)) {
      const count = finiteNumber(rawCount);
      if (count !== null) {
        byHost[displayHostName(rawHost)] = Math.max(0, Math.round(count));
      }
    }
  }
  return {
    usable: true,
    ageSec,
    byHost,
    detail: `Active fleet-managed CLI lanes checked ${formatAgeShort(ageSec)} (includes idle/blocked live processes; excludes ad-hoc manual terminals)`,
  };
}

export function formatAgeShort(ageSec: number | null): string {
  if (ageSec === null) return "age unknown";
  if (ageSec < 60) return `${ageSec}s ago`;
  const mins = Math.floor(ageSec / 60);
  if (mins < 60) return `${mins}m ago`;
  return `${Math.floor(mins / 60)}h ago`;
}

function shortGpuName(raw: string): string {
  const cleaned = raw
    .replace(/^NVIDIA\s+GeForce\s+/i, "")
    .replace(/^NVIDIA\s+/i, "")
    .replace(/\s+Laptop\s+GPU$/i, "")
    .replace(/^Intel\(R\)\s+/i, "Intel ")
    .replace(/\(R\)|\(TM\)/gi, "")
    .replace(/\s+Graphics$/i, "")
    .trim();
  return cleaned || raw.trim();
}

export function formatCliSessionsSummary(
  fleet: number | null,
  manual: number | null,
): string {
  if (fleet !== null && manual !== null) {
    return `${fleet} fleet, ${manual} manual`;
  }
  if (fleet !== null) {
    return `${fleet} fleet, manual unknown`;
  }
  if (manual !== null) {
    return `fleet unknown, ${manual} manual`;
  }
  return "Unknown";
}

export function resolveGpuState(system: Record<string, unknown> | undefined): GpuTelemetryState {
  if (!system || typeof system !== "object") {
    return { kind: "unread", percent: null, label: "Unread", detail: "Host telemetry unavailable" };
  }
  const gpu = system.gpu as Record<string, unknown> | undefined;
  const gpus = Array.isArray(gpu?.gpus) ? (gpu.gpus as Array<Record<string, unknown>>) : [];
  if (gpus.length > 0) {
    const utils = gpus
      .map((g) => finiteNumber(g.utilization_percent ?? g.gpu_util_percent ?? g.utilization ?? g.load_percent))
      .filter((v): v is number => v !== null);
    const maxUtil = utils.length > 0 ? Math.max(...utils) : null;
    const rawNames = gpus
      .map((g) => String(g.name || g.model || "").trim())
      .filter(Boolean);
    const primaryShort = rawNames.length > 0 ? shortGpuName(rawNames[0]) : "";
    const vramPct = finiteNumber(gpus[0]?.vram_percent);
    const detailParts = [
      rawNames.join(", ") || `${gpus.length} GPU detected`,
      vramPct !== null ? `VRAM ${Math.round(vramPct)}%` : null,
    ].filter(Boolean);
    const pctText = maxUtil !== null ? `${Math.round(maxUtil)}%` : `${gpus.length} GPU`;
    const label =
      primaryShort && primaryShort.toLowerCase() !== "gpu"
        ? `${primaryShort} · ${pctText}`
        : pctText;
    return {
      kind: "reading",
      percent: maxUtil,
      label,
      detail: detailParts.join(" · "),
    };
  }

  if (gpu?.status === "integrated_only" || gpu?.integrated_only === true) {
    return {
      kind: "integrated_only",
      percent: null,
      label: "Integrated only",
      detail: "Integrated graphics only (no discrete GPU)",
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
  cliInventory: CliInventorySummary | null | undefined,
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
    : null) as (HostHealthGaugeData & {
    cpu_percent?: number | null;
    memory_percent?: number | null;
    metrics_source?: string;
  }) | null;

  const hmc = sys.host_metrics_cache as Record<string, unknown> | undefined;
  const memObj = sys.memory as Record<string, unknown> | undefined;
  const cpuObj = sys.cpu as Record<string, unknown> | undefined;
  const isNativeLinux = memObj?.source === "linux";
  const wslCacheUntrusted =
    !isNativeLinux &&
    hostHealth?.cpu_percent == null &&
    hostHealth?.memory_percent == null &&
    (hmc?.status === "unknown" ||
      hmc?.status === "stale" ||
      memObj?.source === "unknown" ||
      cpuObj?.host_source === "unknown");

  const trustLoad = online && !stale && !wslCacheUntrusted;
  const cpuPercent = trustLoad
    ? (finiteNumber(hostHealth?.cpu_percent) ??
      finiteNumber(cpuObj?.percent_1m_avg) ??
      finiteNumber(cpuObj?.percent))
    : null;
  const total = finiteNumber(memObj?.total_gb);
  const available = finiteNumber(memObj?.available_gb);
  const derivedMemoryPercent = total !== null && total > 0 && available !== null && available >= 0 && available <= total
    ? (1 - available / total) * 100 : null;
  const memoryPercent = trustLoad
    ? (finiteNumber(hostHealth?.memory_percent) ?? finiteNumber(memObj?.percent) ?? derivedMemoryPercent)
    : null;
  const ioPressurePercent = online && !stale ? extractIoPressure(sys.io_pressure as IoPressureSnapshot | number | null) : null;
  const gpu = !online
    ? { kind: "unread" as const, percent: null, label: "Unread" as const, detail: "Host offline" }
    : stale
      ? { kind: "unread" as const, percent: null, label: "Unread" as const, detail: "Host telemetry stale" }
      : resolveGpuState(sys);

  const hostRunners = runners.filter((r) => canonicalMachineName(r.machine || "") === name);
  const runnerCapObj = sys.runner_capacity as Record<string, unknown> | undefined;
  const freshRunners = online && !stale;
  const busyRunners = freshRunners
    ? (finiteNumber(hostHealth?.busy) ??
      (hostRunners.length > 0 ? hostRunners.filter((r) => r.status === "online" && r.busy).length : null))
    : null;
  const onlineRunners = freshRunners
    ? (finiteNumber(hostHealth?.online) ??
      (hostRunners.length > 0 ? hostRunners.filter((r) => r.status === "online").length : null))
    : null;
  const capRunners = freshRunners
    ? (finiteNumber(hostHealth?.cap) ??
      finiteNumber(runnerCapObj?.max_runners) ??
      (hostRunners.length > 0 ? hostRunners.length : null))
    : null;

  const cliResolved = resolveCliInventory(cliInventory, nowMs);
  const nameLower = name.toLowerCase();
  const matchedCliKey = Object.keys(cliResolved.byHost).find((k) => k.toLowerCase() === nameLower);
  const hasHostInCli = matchedCliKey !== undefined;
  const inventoryFleet = online && cliResolved.usable && hasHostInCli ? cliResolved.byHost[matchedCliKey] : null;
  const cliAgeSec = cliResolved.usable ? cliResolved.ageSec : null;
  const rawCliProbe = sys.cli_sessions as Record<string, unknown> | undefined;
  const rawManual =
    online && !stale && rawCliProbe?.status === "ok" ? finiteNumber(rawCliProbe.manual) : null;
  const manualCliSessions = rawManual !== null && rawManual >= 0 ? Math.round(rawManual) : null;
  const rawProbeFleet =
    online && !stale && rawCliProbe?.status === "ok" ? finiteNumber(rawCliProbe.fleet) : null;
  const probeFleet = rawProbeFleet !== null && rawProbeFleet >= 0 ? Math.round(rawProbeFleet) : null;
  const cliSessions =
    inventoryFleet !== null && probeFleet !== null
      ? Math.max(inventoryFleet, probeFleet)
      : (inventoryFleet ?? probeFleet);
  const manualNote = !online
    ? "Host offline"
    : stale
      ? "Manual CLI probe stale"
      : manualCliSessions !== null
        ? "Manual CLI count from 30s host probe (count-only, no PII)"
        : "Manual CLI sessions unreadable";
  const fleetNote = !online
    ? "Host offline"
    : cliResolved.usable && !hasHostInCli
      ? "Host missing from CLI inventory"
      : cliResolved.detail;
  const cliDetail = !online ? "Host offline" : `${fleetNote} · ${manualNote}`;

  const staleNativeCacheHealth =
    isNativeLinux &&
    hostHealth?.metrics_source === "cache" &&
    hostHealth.cpu_percent == null &&
    hostHealth.memory_percent == null &&
    (cpuPercent !== null || memoryPercent !== null);

  let healthLevel: CapacityHealthLevel;
  if (!online) {
    healthLevel = "offline";
  } else if (stale) {
    healthLevel = "unknown";
  } else if (
    !staleNativeCacheHealth &&
    (hostHealth?.level === "green" || hostHealth?.level === "amber" || hostHealth?.level === "red")
  ) {
    healthLevel = hostHealth.level;
  } else if (cpuPercent === null && memoryPercent === null) {
    healthLevel = "unknown";
  } else {
    const peak = Math.max(cpuPercent ?? 0, memoryPercent ?? 0);
    healthLevel = peak >= LOAD_DANGER ? "red" : peak >= LOAD_WARNING ? "amber" : "green";
  }

  if (online && !stale && ioPressurePercent !== null) {
    if (ioPressurePercent >= IO_DANGER_THRESHOLD) {
      healthLevel = "red";
    } else if (ioPressurePercent >= IO_WARN_THRESHOLD && (healthLevel === "green" || healthLevel === "unknown")) {
      healthLevel = "amber";
    }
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
      ioPressurePercent !== null && ioPressurePercent >= IO_WARN_THRESHOLD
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
    manualCliSessions,
    cliAgeSec,
    cliDetail,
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
