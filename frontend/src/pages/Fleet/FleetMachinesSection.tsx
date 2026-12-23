import React, { useState } from "react";
import { formatBytes } from "../../components/formatters";
import { FLEET_ACTIONS, type FleetRowActionKey } from "./fleetActions";
import { FleetRowActions } from "./FleetRowActions";
import { extractHostCapacity, formatAgeShort } from "./fleetCapacity";
import { useVisibilityInterval } from "../../hooks/useVisibilityInterval";

function percent(value?: number | null) {
  return typeof value === "number" && value >= 0 && value <= 100 ? Math.round(value) + "%" : "Unknown";
}

export interface StorageDevice {
  device?: string;
  mountpoint?: string;
  percent?: number;
  total_bytes?: number;
  used_bytes?: number;
}

export interface IoPressureWindow {
  avg10?: number;
  avg60?: number;
  avg300?: number;
  total?: number;
}

export interface IoPressureSnapshot {
  some?: IoPressureWindow;
  full?: IoPressureWindow;
}

export interface MachineNode {
  name: string;
  online?: boolean;
  dashboard_reachable?: boolean;
  role?: string;
  offline_reason?: string;
  offline_detail?: string;
  last_seen?: string | null;
  health?: {
    runners_registered?: number;
  };
  system?: {
    timestamp?: string;
    cpu?: {
      percent?: number;
      percent_1m_avg?: number;
      count?: number;
      load_avg?: number[];
    };
    memory?: {
      percent?: number;
      used?: number;
      total?: number;
    };
    swap?: {
      percent?: number;
    };
    io_pressure?: IoPressureSnapshot | number | null;
    storage?: StorageDevice[];
    os?: {
      wsl_distro?: string;
      kernel?: string;
    };
  };
}

function formatIoPressureSummary(io?: IoPressureSnapshot | number | null): {
  compact: string | null;
  detail: string | null;
} {
  if (typeof io === "number" && Number.isFinite(io)) {
    const formatted = `${io.toFixed(1)}%`;
    return { compact: formatted, detail: formatted };
  }
  if (io && typeof io === "object") {
    const full10 = io.full?.avg10;
    const some10 = io.some?.avg10;
    const hasFull = typeof full10 === "number" && Number.isFinite(full10);
    const hasSome = typeof some10 === "number" && Number.isFinite(some10);
    if (hasFull || hasSome) {
      const primary = hasFull ? full10! : some10!;
      const compact = `${primary.toFixed(1)}%`;
      const detail =
        hasFull && hasSome
          ? `full ${full10!.toFixed(1)}% · some ${some10!.toFixed(1)}%`
          : compact;
      return { compact, detail };
    }
  }
  return { compact: null, detail: null };
}

export interface FleetMachinesSectionProps {
  machines?: MachineNode[];
  nodes?: MachineNode[];
  runnersUnavailable?: boolean;
  runners?: Array<{
    id: number;
    name: string;
    status: string;
    busy: boolean;
    labels?: Array<{ name?: string } | string>;
    machine?: string;
  }>;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
  onAskMaintenance?: (machineName: string, actionPrompt: string) => void;
  onControlAction?: (action: string) => void;
  onMaintenanceAction?: (target: string, actionKey: FleetRowActionKey, isMachine: boolean) => void;
}

export const FleetMachinesSection: React.FC<FleetMachinesSectionProps> = ({
  machines,
  nodes,
  runners = [],
  runnersUnavailable,
  loading = false,
  error = null,
  onRetry,
  onAskMaintenance,
  onControlAction: _onControlAction,
  onMaintenanceAction,
}) => {
  const machineList = machines || nodes || [];
  const [, tick] = React.useReducer(n => n + 1, 0);
  useVisibilityInterval(tick, 15000);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  const toggleExpand = (name: string) => {
    setExpanded((prev) => ({ ...prev, [name]: !prev[name] }));
  };

  const runnersByMachine: Record<string, typeof runners> = {};
  (runnersUnavailable ? [] : runners).forEach((r) => {
    const mName = r.machine || "Unknown";
    if (!runnersByMachine[mName]) runnersByMachine[mName] = [];
    runnersByMachine[mName].push(r);
  });

  return (
    <div
      id="machines"
      role="region"
      aria-label="Fleet Machines"
      className="fleet-machines-section"
    >
      <h2>Fleet Machines ({machineList.length})</h2>
      {error && (
        <div role="alert">
          <span>Failed to load machines: {error}</span>
          {onRetry && <button type="button" onClick={onRetry}>Retry</button>}
        </div>
      )}
      {!machineList.length ? (
        <p>{loading ? "Loading machine telemetry…" : !error && "No machines registered in the fleet."}</p>
      ) : (
        <div>
          <table aria-label="Machine inventory">
            <thead>
              <tr>
                <th><span className="visually-hidden">Expand</span></th>
                <th>Machine</th><th>Reachability</th><th>Runners</th>
                <th>Resources</th><th>Last seen</th><th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {machineList.map((m) => {
                const reading = extractHostCapacity(m, [], null);
                const stale = reading.stale || !!error;
                const online = m.online === true && reading.online;
                const status = stale ? "Stale" : !reading.online ? "Offline" : online ? "Online" : "Unknown";
                const ioFormatted = formatIoPressureSummary(online && !stale ? m.system?.io_pressure : null);
                const isExp = Boolean(expanded[m.name]);
                const mRunners = runnersByMachine[m.name] || [];
                const onlineRunners = mRunners.filter((r) => r.status === "online").length;

                return (
                  <React.Fragment key={m.name}>
                    <tr className="inventory-row">
                      <td>
                        <button type="button" aria-expanded={isExp} aria-label={`expand ${m.name} telemetry`}
                          onClick={() => toggleExpand(m.name)}>{isExp ? "−" : "+"}</button>
                      </td>
                      <td><strong>{m.name}</strong>
                        {m.system?.os?.wsl_distro && <small>{m.system.os.wsl_distro}</small>}
                      </td>
                      <td><span data-state={status}>{status}</span></td>
                      <td data-label="Runners">{runnersUnavailable ? "Unavailable" : `${onlineRunners} / ${mRunners.length}`}</td>
                      <td data-label="Resources">
                        {online && !stale
                          ? `CPU ${percent(reading.cpuPercent)} · RAM ${percent(reading.memoryPercent)}` +
                            (ioFormatted.compact ? ` · IO ${ioFormatted.compact}` : "")
                          : m.offline_reason || "Unavailable"}
                      </td>
                      <td data-label="Last seen">{formatAgeShort(reading.readingAgeSec)}</td>
                      <td>
                        <div className="inventory-actions">
                          <FleetRowActions
                            target={m.name}
                            isMachine={true}
                            onSelectAction={(actionKey) => {
                              if (onMaintenanceAction) {
                                onMaintenanceAction(m.name, actionKey, true);
                              } else {
                                onAskMaintenance?.(m.name, `${FLEET_ACTIONS[actionKey]?.label || actionKey} machine ${m.name}`);
                              }
                            }}
                          />
                          <button
                            type="button"
                            onClick={() => onAskMaintenance?.(m.name, `Inspect and maintain machine ${m.name}`)}
                            aria-label={`Ask Maintenance about ${m.name}`}
                          >
                            Ask Maintenance
                          </button>
                        </div>
                      </td>
                    </tr>
                    {isExp && (
                      <tr className="inventory-details">
                        <td colSpan={7} style={{ padding: "10px 16px" }}>
                          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 200px), 1fr))", gap: 16 }}>
                            <div>
                              <div style={{ fontWeight: 600, color: "var(--text-secondary)", marginBottom: 4 }}>
                                OS & System Details
                              </div>
                              <div>WSL Distro: {m.system?.os?.wsl_distro || "Unknown"}</div>
                              <div>CPU Cores: {m.system?.cpu?.count || "-"}</div>
                              {online && !stale && !!m.system?.memory?.total && (
                                <div>
                                  Memory: {m.system.memory.used == null ? "Unknown" : formatBytes(m.system.memory.used)} / {formatBytes(m.system.memory.total)}
                                </div>
                              )}
                              {ioFormatted.detail && (
                                <div data-testid={`io-pressure-${m.name}`}>
                                  IO Pressure (PSI): {ioFormatted.detail}
                                </div>
                              )}
                            </div>
                            {m.system?.storage && m.system.storage.length > 0 && (
                              <div>
                                <div style={{ fontWeight: 600, color: "var(--text-secondary)", marginBottom: 4 }}>
                                  Storage Devices
                                </div>
                                {m.system.storage.map((d, i) => (
                                  <div key={i} style={{ fontSize: 11 }}>
                                    {d.device || d.mountpoint}: {online && !stale ? percent(d.percent) : "Unknown"}
                                    {online && !stale && !!d.total_bytes && d.used_bytes != null && ` (${formatBytes(d.used_bytes)} / ${formatBytes(d.total_bytes)})`}
                                  </div>
                                ))}
                              </div>
                            )}
                            <div>
                              <div style={{ fontWeight: 600, color: "var(--text-secondary)", marginBottom: 4 }}>
                                Runner Pool ({runnersUnavailable ? "Unavailable" : mRunners.length})
                              </div>
                              {mRunners.length > 0 ? (
                                mRunners.map((r) => (
                                  <div key={r.id} style={{ fontSize: 11, color: "var(--text-secondary, #c9d1d9)" }}>
                                    • {r.name} ({r.busy ? "busy" : r.status})
                                  </div>
                                ))
                              ) : (
                                <div style={{ fontSize: 11, color: "var(--text-secondary)" }}>{runnersUnavailable ? "Runner feed unavailable" : "No runners bound"}</div>
                              )}
                            </div>
                          </div>
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
};
