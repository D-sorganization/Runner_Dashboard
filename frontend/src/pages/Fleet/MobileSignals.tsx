import { useEffect, useState } from "react";
import { useVisibilityInterval } from "../../hooks/useVisibilityInterval";
import { extractHostCapacity, formatAgeShort } from "./fleetCapacity";
import type { FleetCapacityTilesProps } from "./FleetCapacityTiles";
import { normalizeHostLanesPayload } from "./hostLanes";

type Count = number | "unknown" | "…";

function pausedCount(data: unknown): Count {
  if (!data || typeof data !== "object" || !("hosts" in data) || !Array.isArray(data.hosts)) return "unknown";
  const { hosts } = normalizeHostLanesPayload(data);
  const current = hosts.filter(host => !host.stale && host.online);
  if (!current.length) return "unknown";
  return current.flatMap(host => host.repos).flatMap(repo => repo.lanes)
    .filter(lane => lane.status.toLowerCase() === "paused").length;
}

function pendingCount(data: unknown): Count {
  if (!data || typeof data !== "object" || !("queued" in data) || ("stale" in data && data.stale)) return "unknown";
  return typeof data.queued === "number" && Number.isSafeInteger(data.queued) && data.queued >= 0
    ? data.queued : "unknown";
}

function useCount(url: string, read: (data: unknown) => Count, tick: number) {
  const [count, setCount] = useState<Count>("…");
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    fetch(url, { signal })
      .then(response => response.ok ? response.json() : null)
      .then(read)
      .catch(() => "unknown" as const)
      .then(value => { if (!signal.aborted) setCount(value); });
    return () => controller.abort();
  }, [url, read, tick]);
  return count;
}

export function MobileSignals({ nodes }: Pick<FleetCapacityTilesProps, "nodes">) {
  const [now, setNow] = useState(Date.now);
  useVisibilityInterval(() => setNow(Date.now()), 30_000);
  const pending = useCount("/api/stats", pendingCount, now);
  const paused = useCount("/api/coordination/host-lanes", pausedCount, now);
  const samples = nodes.map(node => extractHostCapacity(node, [], null, now));
  const stale = samples.filter(tile => tile.stale);
  const oldest = Math.max(...stale.map(tile => tile.readingAgeSec ?? 0));
  const attention = samples.filter(tile => tile.healthLevel === "amber" || tile.healthLevel === "red").length;

  return (
    <div className="mobile-signals">
      <div role="status" aria-label="Fleet signals" aria-live="polite" aria-atomic="true">
        <span className="signal-pending">Pending {pending}</span>
        <span data-state={Number(paused) > 0 ? "paused" : undefined}>Paused {paused}</span>
        <span data-state={attention ? "attention" : undefined}>Attention {attention}</span>
        <span data-state={stale.length ? "stale" : undefined}>Stale {stale.length}</span>
      </div>
      {/* Age ticks remain readable without repeatedly speaking an unchanged state. */}
      <div className="signal-age">{stale.length > 0 &&
        `Stale · ${stale.length > 1 ? "oldest" : "last"} sample ${formatAgeShort(oldest)}`}</div>
    </div>
  );
}
