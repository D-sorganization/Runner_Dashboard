import { KpiHeader } from "./KpiHeader";
import React from "react";
import { ServerGlyph, AlertGlyph } from "../decompIcons";

export interface FleetStatusBannerProps {
  /**
   * Page-wide refresh in flight. Since #5216 the banner's readiness is derived
   * from its own inputs (runners/nodes/failedSources), never from this flag —
   * one stalled telemetry source must not blank the KPI boxes.
   */
  loading?: boolean;
  runnersLoaded: boolean;
  /**
   * The `/api/stats` sample has answered. Optional so callers that never
   * decoupled the sources keep the pre-#5297 behaviour.
   */
  statsLoaded?: boolean;
  nodesLoaded: boolean;
  failedSources?: string[];
  isStale?: boolean;
  ageMinutes?: number;
  error?: string | null;
  runners?: Array<{ id: number; name: string; status: string; busy: boolean; [key: string]: unknown }>;
  stats?: Record<string, unknown>;
  driftInfo?: { is_drifted?: boolean; summary?: string } | null;
  deployment?: Record<string, unknown>;
  onRetry?: () => void;
  onOpenDeployment?: () => void;
}

export const FleetStatusBanner: React.FC<FleetStatusBannerProps> = ({
  runnersLoaded,
  statsLoaded,
  nodesLoaded,
  failedSources = [],
  isStale = false,
  ageMinutes,
  error = null,
  runners = [],
  stats = {},
  driftInfo = null,
  onRetry,
  onOpenDeployment,
}) => {
  // The verdict needs every core source; each KPI below needs only its own
  // source, so a refused or slow node-telemetry call cannot blank the rest (#5297).
  const overallReady = runnersLoaded && nodesLoaded && failedSources.length === 0 && !error;
  const statsReady = statsLoaded ?? overallReady;

  const onlineCount = runners.filter((r) => r.status === "online").length;
  const busyCount = runners.filter((r) => r.busy).length;
  const offlineCount = runners.filter((r) => r.status !== "online").length;

  let statusTitle = "Fleet Operational";
  let statusSummary = "All systems nominal";
  let statusClass = "status-banner--nominal";

  if (failedSources.length > 0 || error) {
    statusTitle = "Fleet Unknown";
    const failDetail = failedSources.length > 0 ? failedSources.join("; ") : (error || "telemetry failure");
    statusSummary = `Fleet status unknown — ${failDetail}`;
    statusClass = "status-banner--failing";
  } else if (!runnersLoaded || !nodesLoaded) {
    statusTitle = "Fleet Unknown";
    statusSummary = "Checking fleet…";
    statusClass = "status-banner--unknown";
  } else if (isStale) {
    statusTitle = "Fleet Stale";
    statusSummary = "Telemetry stale (> 60s without successful update)";
    statusClass = "status-banner--stale";
  } else if (offlineCount > 0) {
    statusTitle = "Fleet Degraded";
    statusSummary = `${offlineCount} runner${offlineCount > 1 ? "s" : ""} offline`;
    statusClass = "status-banner--degraded";
  }

  return (
    <div
      role="region"
      aria-label="Fleet status"
      className={`fleet-status-banner ${statusClass}`}
    >
      <KpiHeader total={runners.length} online={onlineCount} busy={busyCount} offline={offlineCount}
        runnersReady={runnersLoaded} statsReady={statsReady} stats={stats} ageMinutes={ageMinutes} stale={isStale} />
      <div className="fleet-health">
        <div role="status" aria-atomic="true">
          <ServerGlyph size={24} />
          <div>
            <strong>{statusTitle}</strong>
            <div>{statusSummary}</div>
          </div>
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          {driftInfo?.is_drifted && (
            <button
              type="button"
              onClick={onOpenDeployment}
              className="btn btn--warning"
              style={{ fontSize: 12, padding: "4px 8px" }}
            >
              <AlertGlyph size={12} /> Deployment drift detected
            </button>
          )}
          {onOpenDeployment && (
            <button
              type="button"
              onClick={onOpenDeployment}
              className="btn"
              style={{ fontSize: 12, padding: "4px 8px" }}
            >
              Deployment state
            </button>
          )}
          {onRetry && (
            <button
              type="button"
              onClick={onRetry}
              className="btn"
              style={{
                fontSize: 12, padding: "4px 10px",
                // Reserve the retry slot so a stale sample never moves its sibling.
                visibility: failedSources.length || error || isStale ? "visible" : "hidden",
              }}
            >
              Retry Check
            </button>
          )}
        </div>
      </div>

      {/* Section Quick-Jump Nav Links */}
      <div
        style={{
          display: "flex",
          gap: 12,
          marginTop: 12,
          paddingTop: 8,
          borderTop: "1px solid var(--border-subtle, rgba(240, 246, 252, 0.1))",
          fontSize: 12,
        }}
      >
        <span style={{ color: "var(--text-secondary, #c9d1d9)", fontWeight: 500 }}>Jump to:</span>
        <a href="#machines" style={{ color: "var(--text-primary, #c9d1d9)", textDecoration: "underline", fontWeight: 500 }}>
          Machines
        </a>
        <a href="#runners" style={{ color: "var(--text-primary, #c9d1d9)", textDecoration: "underline", fontWeight: 500 }}>
          Runners
        </a>
        <a href="#alerts" style={{ color: "var(--text-primary, #c9d1d9)", textDecoration: "underline", fontWeight: 500 }}>
          Alerts & Audit
        </a>
        <a href="#events" style={{ color: "var(--text-primary, #c9d1d9)", textDecoration: "underline", fontWeight: 500 }}>
          Event Log
        </a>
      </div>
    </div>
  );
};
