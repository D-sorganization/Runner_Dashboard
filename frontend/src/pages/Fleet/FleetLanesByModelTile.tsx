import React, { useMemo } from "react";
import { Badge } from "../../primitives/Badge";
import {
  buildLanesByModel,
  UNKNOWN_LABEL,
  type LaneByModelGroup,
} from "./lanesByModel";

/**
 * One Lanes-by-model tile (#5675): running lanes grouped by provider, with
 * host/cloud placement, model and reasoning. Unknown values are shown as
 * "Unknown", never guessed. Data comes from the same host-lanes payload as
 * FleetHostLanesSection, so the tile adds no second fetch.
 */

export interface FleetLanesByModelTileProps {
  payload: unknown;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
}

const MUTED_TEXT = {
  color: "var(--text-muted, #8b949e)",
  fontSize: 12,
} as const;

function LaneLine({ label, value }: { label: string; value: string }) {
  return (
    <span>
      <span style={{ color: "var(--text-muted, #8b949e)" }}>{label}: </span>
      <span
        style={{
          color:
            value === UNKNOWN_LABEL
              ? "var(--text-muted, #8b949e)"
              : "var(--text-primary, #c9d1d9)",
        }}
      >
        {value}
      </span>
    </span>
  );
}

function GroupBlock({ group }: { group: LaneByModelGroup }) {
  return (
    <div
      data-testid={`lanes-by-model-${group.provider.toLowerCase()}`}
      style={{
        borderTop: "1px solid var(--border-subtle, rgba(139,148,158,0.16))",
        paddingTop: 8,
        marginTop: 8,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <span style={{ fontWeight: 600, fontSize: 13, color: "var(--text-primary, #c9d1d9)" }}>
          {group.provider}
        </span>
        <Badge size="sm" tone="neutral">
          {group.lanes.length}
        </Badge>
      </div>
      {group.lanes.map((lane) => (
        <div key={`${lane.session}:${lane.repo}`} style={{ marginTop: 4, fontSize: 12 }}>
          <span style={{ fontWeight: 600, color: "var(--text-primary, #c9d1d9)" }}>{lane.session}</span>{" "}
          <LaneLine label="Host/cloud" value={lane.hostLabel} />{" "}
          <LaneLine label="Placement" value={lane.surfaceLabel} />{" "}
          <LaneLine label="Model" value={lane.modelLabel} />{" "}
          <LaneLine label="Reasoning" value={lane.reasoningLabel} />{" "}
          <LaneLine label="Status" value={lane.status} />
        </div>
      ))}
    </div>
  );
}

export function FleetLanesByModelTile({
  payload,
  loading = false,
  error = null,
  onRetry,
}: FleetLanesByModelTileProps): React.ReactElement {
  const data = useMemo(() => buildLanesByModel(payload), [payload]);
  const pending = loading && data.total === 0;

  return (
    <div
      role="region"
      aria-label="Lanes by model"
      className="section section--stacked fleet-lanes-by-model-tile"
      style={{
        border: "1px solid var(--border, #30363d)",
        borderRadius: 8,
        background: "var(--bg-secondary, #161b22)",
        padding: "16px 20px",
        marginBottom: 16,
      }}
    >
      <div style={{ marginBottom: 12 }}>
        <h2
          style={{
            fontSize: 16,
            fontWeight: 600,
            color: "var(--text-primary, #c9d1d9)",
            margin: 0,
          }}
        >
          Lanes by model ({data.total})
        </h2>
        <span style={MUTED_TEXT}>
          Running lanes by provider, with host/cloud, model and reasoning
        </span>
      </div>
      {error ? (
        <div
          role="alert"
          style={{
            padding: "10px 14px",
            borderRadius: 6,
            background: "rgba(248, 81, 73, 0.15)",
            border: "1px solid var(--border-red, #da3633)",
            color: "var(--accent-red, #f85149)",
            fontSize: 13,
            marginBottom: 12,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <span>Failed to load lanes by model: {error}</span>
          {onRetry ? (
            <button
              type="button"
              onClick={onRetry}
              aria-label="Retry"
              className="btn btn--small"
              style={{
                background: "transparent",
                color: "var(--accent-red, #f85149)",
                border: "1px solid var(--border-red, #da3633)",
              }}
            >
              Retry
            </button>
          ) : null}
        </div>
      ) : null}
      {data.warnings.length ? (
        <div style={{ ...MUTED_TEXT, marginBottom: 8 }}>
          {data.warnings.map((warning) => (
            <div key={warning}>{warning}</div>
          ))}
        </div>
      ) : null}
      {pending ? (
        <div style={{ padding: 24, textAlign: "center", ...MUTED_TEXT }}>
          Loading lanes by model...
        </div>
      ) : data.total === 0 ? (
        <div style={MUTED_TEXT}>
          {error || data.warnings.length ? "No running lanes reported (some sources unavailable)" : "No running lanes"}
        </div>
      ) : (
        data.groups.map((group) => <GroupBlock key={group.provider} group={group} />)
      )}
    </div>
  );
}

export default FleetLanesByModelTile;
