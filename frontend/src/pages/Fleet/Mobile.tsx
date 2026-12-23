import { useCallback, useEffect, useMemo, useState } from "react";
import { SkeletonCard, SkeletonLine } from "../../primitives/Skeleton";
import { PullToRefresh } from "../../primitives/PullToRefresh";
import { useHaptic } from "../../hooks/useHaptic";
import { useVisibilityInterval } from "../../hooks/useVisibilityInterval";
import { extractHostCapacity } from "./fleetCapacity";
import { KpiHeader } from "./KpiHeader";
import { MobileSignals } from "./MobileSignals";
import { FleetCapacityTiles } from "./FleetCapacityTiles";
import type { CliInventorySummary } from "./fleetCapacity";
import { RunnerCard } from "./RunnerCard";
import { StatusPill } from "./StatusPill";
import type { MachineNode } from "./FleetMachinesSection";

interface FleetNode {
  status?: string;
  hostname?: string;
  cpu_percent: number | null;
  memory_percent: number | null;
  uptime_seconds: number | null;
  current_job?: string | null;
}

type FilterStatus = "all" | "online" | "busy" | "offline";

/** The subset of a `/api/fleet/nodes` entry this view reads. */
interface FleetNodesEntry {
  name: string;
  online?: boolean;
  last_seen?: string;
  system?: { hostname?: string; uptime_seconds?: number };
}

/** The RunnerCard status for a node: running counts as busy, anything unknown as offline. */
function cardStatus(node: FleetNode): "online" | "busy" | "offline" {
  const s = node.status?.toLowerCase() || "offline";
  if (s === "online") return "online";
  return s === "busy" || s === "running" ? "busy" : "offline";
}

/** Map one `/api/fleet/nodes` entry onto the card's flat view model. */
function toFleetNode(node: FleetNodesEntry): FleetNode {
  const tile = extractHostCapacity(node, [], null);
  const uptime = node.system?.uptime_seconds;
  return {
    status: node.online && tile.online ? "online" : "offline",
    hostname: node.system?.hostname || node.name,
    cpu_percent: tile.cpuPercent,
    memory_percent: tile.memoryPercent,
    uptime_seconds: tile.online && !tile.stale && uptime != null && Number.isFinite(uptime) && uptime >= 0
      ? uptime : null,
    current_job: null,
  };
}

export function FleetMobile() {
  const [data, setData] = useState<Record<string, FleetNode>>({});
  const [rawNodes, setRawNodes] = useState<Array<MachineNode & { system?: Record<string, unknown> }>>([]);
  const [cliInventory, setCliInventory] = useState<CliInventorySummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<FilterStatus>("all");
  const [lastSuccess, setLastSuccess] = useState<number>();
  const [ageMinutes, setAgeMinutes] = useState<number>();
  useVisibilityInterval(() => {
    if (lastSuccess !== undefined) setAgeMinutes(Math.max(0, Math.floor((Date.now() - lastSuccess) / 60_000)));
  }, 5000);
  const [refreshing, setRefreshing] = useState(false);

  const fetchFleet = useCallback(async () => {
    try {
      // /api/fleet/nodes is the per-machine contract (online flag plus
      // system telemetry); /api/fleet/status is raw telemetry with no status.
      // ?fields=compact drops the embedded /api/system + /api/health blocks
      // this view never reads, cutting payload size for mobile polling (#3719).
      const resp = await fetch("/api/fleet/nodes?fields=compact");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const json = await resp.json();
      const byName: Record<string, FleetNode> = {};
      const nodeList = Array.isArray(json?.nodes) ? json.nodes : [];
      for (const node of nodeList) {
        if (node?.name) byName[node.name] = toFleetNode(node);
      }
      setLastSuccess(Date.now());
      setAgeMinutes(0);
      setData(byName);
      setRawNodes(nodeList);
      setCliInventory(json?.cli_inventory ?? null);
      setError(null);
    } catch (e) {
      setError((e instanceof Error ? e.message : String(e)) || "Failed to load fleet data");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    fetchFleet();
  }, [fetchFleet]);
  useVisibilityInterval(fetchFleet, 30000);

  const nodes = useMemo(() => Object.entries(data), [data]);

  const { total, online, busy, offline } = useMemo(() => {
    let o = 0, b = 0, f = 0;
    for (const [, n] of nodes) {
      const s = n.status?.toLowerCase() || "";
      if (s === "online") o++;
      else if (s === "busy" || s === "running") b++;
      else f++;
    }
    return { total: nodes.length, online: o, busy: b, offline: f };
  }, [nodes]);

  const filtered = useMemo(() => {
    if (filter === "all") return nodes;
    return nodes.filter(([, n]) => {
      const s = n.status?.toLowerCase() || "";
      if (filter === "busy") return s === "busy" || s === "running";
      return s === filter;
    });
  }, [nodes, filter]);

  const { controlTowerPools, otherNodes } = useMemo(() => {
    const ctPools: Array<[string, FleetNode]> = [];
    const others: Array<[string, FleetNode]> = [];
    for (const [name, node] of filtered) {
      if (name.startsWith("node-a")) {
        ctPools.push([name, node]);
      } else {
        others.push([name, node]);
      }
    }
    // One node-a entry is just a machine; the pool heading only helps with several.
    if (ctPools.length < 2) return { controlTowerPools: [], otherNodes: [...ctPools, ...others] };
    return { controlTowerPools: ctPools, otherNodes: others };
  }, [filtered]);

  const haptic = useHaptic();

  const handleRefresh = useCallback(async () => {
    haptic.medium();
    setRefreshing(true);
    await fetchFleet();
    haptic.success();
  }, [fetchFleet, haptic]);

  if (loading) {
    return (
      <div
        aria-busy="true"
        aria-label="Loading fleet"
        aria-live="polite"
        className="fleet-mobile-loading"
        style={{ padding: "12px", display: "flex", flexDirection: "column", gap: "10px" }}
      >
        <SkeletonLine height={18} width="40%" />
        <SkeletonCard lines={3} />
        <SkeletonCard lines={3} />
        <SkeletonCard lines={3} />
      </div>
    );
  }

  if (error && nodes.length === 0) {
    return (
      <div aria-live="assertive" className="fleet-mobile-error" role="alert" style={{ color: "var(--accent-red)", padding: "24px", textAlign: "center" }}>
        {error}
      </div>
    );
  }

  return (
    <section
      aria-label="Fleet"
      className="fleet-mobile"
      style={{ padding: "0 12px 24px", boxSizing: "border-box", maxWidth: "100%", minWidth: 0 }}
    >
      {/* #5246: telemetry and filters form one secondary strip below the shell
          controls. Wrapping (never a fixed row) keeps the page from scrolling
          sideways at 390px. */}
      <div
        className="fleet-telemetry-strip"
        data-testid="fleet-telemetry-strip"
        style={{ display: "flex", flexDirection: "column", gap: "6px", marginBottom: "12px", maxWidth: "100%", minWidth: 0 }}
      >
        <KpiHeader total={total} online={online} busy={busy} offline={offline}
          stale={!!error || (ageMinutes ?? 0) >= 1} ageMinutes={ageMinutes} />
        <MobileSignals nodes={rawNodes} />
        <div
          className="status-pills"
          role="group"
          aria-label="Filter by status"
          style={{ display: "flex", flexWrap: "wrap", gap: "6px", justifyContent: "center", padding: "4px 0", maxWidth: "100%", minWidth: 0 }}
        >
          <StatusPill count={total} label="All" onClick={() => setFilter("all")} selected={filter === "all"} status="online" />
          <StatusPill count={online} label="Online" onClick={() => setFilter("online")} selected={filter === "online"} status="online" />
          <StatusPill count={busy} label="Busy" onClick={() => setFilter("busy")} selected={filter === "busy"} status="busy" />
          <StatusPill count={offline} label="Offline" onClick={() => setFilter("offline")} selected={filter === "offline"} status="offline" />
        </div>
      </div>
      {refreshing && (
        <div aria-live="polite" style={{ fontSize: "12px", padding: "8px 0", textAlign: "center" }}>
          Refreshing…
        </div>
      )}
      <PullToRefresh onRefresh={handleRefresh} disabled={refreshing}>
        {rawNodes.length > 0 && (
          <div style={{ marginBottom: "12px" }}>
            <FleetCapacityTiles nodes={rawNodes} cliInventory={cliInventory} loading={loading} />
          </div>
        )}
        <div
          className="fleet-list"
          style={{ touchAction: "pan-y", WebkitOverflowScrolling: "touch" }}
        >
          {filtered.length === 0 ? (
            <div className="fleet-empty" style={{ color: "var(--text-muted)", padding: "32px", textAlign: "center" }}>
              No runners match the selected filter.
            </div>
          ) : (
            <>
              {controlTowerPools.length > 0 && (
                <div className="control-tower-pools-container" style={{ marginBottom: "16px" }}>
                  <h4 style={{ margin: "0 0 8px 4px", fontSize: "14px", fontWeight: 600, color: "var(--text-secondary)" }}>
                    node-a Pools
                  </h4>
                  <div style={{ display: "flex", gap: "8px", flexDirection: "row", flexWrap: "wrap" }}>
                    {controlTowerPools.map(([name, node]) => {
                      const status = cardStatus(node);
                      return (
                        <div key={name} style={{ flex: "1 1 calc(50% - 4px)", minWidth: "140px" }}>
                          <RunnerCard
                            cpuPercent={node.cpu_percent}
                            currentJob={node.current_job}
                            machine={node.hostname || name}
                            name={name}
                            ramPercent={node.memory_percent}
                            status={status}
                            uptimeSeconds={node.uptime_seconds}
                          />
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
              {otherNodes.map(([name, node]) => {
                const status = cardStatus(node);
                return (
                  <RunnerCard
                    key={name}
                    cpuPercent={node.cpu_percent}
                    currentJob={node.current_job}
                    machine={node.hostname || name}
                    name={name}
                    ramPercent={node.memory_percent}
                    status={status}
                    uptimeSeconds={node.uptime_seconds}
                  />
                );
              })}
            </>
          )}
        </div>
      </PullToRefresh>
    </section>
  );
}
