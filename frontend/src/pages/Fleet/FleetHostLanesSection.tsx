import React, { useMemo } from "react";
import { Badge, type BadgeTone } from "../../primitives/Badge";
import {
  normalizeHostLanesPayload,
  type HostLanesHostRow,
  type HostLanesPr,
  type HostLanesRepoRow,
} from "./hostLanes";

/**
 * Fleet Home host > repo > lane > PR rows (#5217, epic #5222 slice 3).
 *
 * Renders GET /api/coordination/host-lanes. The Unattributed row is always
 * present: hub sessions live in memory, so after a restart the GitHub-sourced
 * open PRs are the only proof work exists — they must not vanish.
 */

export interface FleetHostLanesSectionProps {
  payload: unknown;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
}

const HOST_TEXT = {
  color: "var(--text-primary, #c9d1d9)",
  fontWeight: 600,
  fontSize: 13,
} as const;
const MUTED_TEXT = {
  color: "var(--text-muted, #8b949e)",
  fontSize: 12,
} as const;
const DIVIDER = {
  borderTop: "1px solid var(--border-subtle, rgba(139,148,158,0.16))",
  paddingTop: 8,
} as const;

function hostTone(host: HostLanesHostRow): { tone: BadgeTone; label: string } {
  if (host.online && !host.stale) return { tone: "success", label: "Online" };
  if (host.stale) return { tone: "warning", label: "Stale" };
  return { tone: "danger", label: "Offline" };
}

function PrLink({ pr }: { pr: HostLanesPr }) {
  return (
    <a
      href={pr.url}
      target="_blank"
      rel="noreferrer"
      style={{ color: "var(--accent-blue, #58a6ff)", fontSize: 12 }}
    >
      #{pr.number} {pr.title}
      {pr.draft ? " (draft)" : ""}
    </a>
  );
}

export function FleetHostLanesSection({
  payload,
  loading = false,
  error = null,
  onRetry,
}: FleetHostLanesSectionProps): React.ReactElement {
  const data = useMemo(() => normalizeHostLanesPayload(payload), [payload]);
  const pending = loading && data.hosts.length === 0;

  return (
    <div
      role="region"
      aria-label="Fleet Host Lanes"
      className="section section--stacked fleet-host-lanes-section"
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
          Fleet Host Lanes ({data.hosts.length})
        </h2>
        <span style={MUTED_TEXT}>
          Host › repo › lane › PR rows, with work no host claims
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
          <span>Failed to load host lanes: {error}</span>
          {onRetry && (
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
          )}
        </div>
      ) : null}

      {data.warnings.length > 0 && !pending ? (
        <div style={{ marginBottom: 8 }}>
          {data.warnings.map((warning) => (
            <div
              key={warning}
              style={{ ...MUTED_TEXT, color: "var(--accent-orange, #d29922)" }}
            >
              {warning}
            </div>
          ))}
        </div>
      ) : null}

      {pending ? (
        <div style={{ padding: 24, textAlign: "center", ...MUTED_TEXT }}>
          Loading host lanes…
        </div>
      ) : (
        data.hosts.map((host) => <HostRow key={host.host} host={host} />)
      )}

      <div data-testid="fleet-unattributed-row" style={DIVIDER}>
        <span style={HOST_TEXT}>Unattributed</span>
        {!data.prsAvailable ? (
          <div
            style={{ ...MUTED_TEXT, color: "var(--accent-orange, #d29922)" }}
          >
            PR links unavailable: the open PR source is still loading
          </div>
        ) : null}
        {data.unattributed.length === 0 && !pending ? (
          <div style={{ ...MUTED_TEXT, marginLeft: 12 }}>
            No unattributed work
          </div>
        ) : null}
        {data.unattributed.map((row) => (
          <RepoRow key={row.repo} row={row} />
        ))}
      </div>
    </div>
  );
}

function HostRow({ host }: { host: HostLanesHostRow }) {
  const { tone, label } = hostTone(host);
  return (
    <div data-testid={`fleet-host-row-${host.host}`} style={DIVIDER}>
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <span style={HOST_TEXT}>{host.host}</span>
        <Badge size="sm" tone={tone}>
          {label}
        </Badge>
        <span style={MUTED_TEXT}>{host.sampleLabel}</span>
      </div>
      {host.repos.length === 0 ? (
        <div style={{ ...MUTED_TEXT, marginLeft: 12 }}>No active lanes</div>
      ) : (
        host.repos.map((row) => <RepoRow key={row.repo} row={row} />)
      )}
    </div>
  );
}

function RepoRow({ row }: { row: HostLanesRepoRow }) {
  return (
    <div style={{ marginTop: 8 }}>
      <span style={{ ...HOST_TEXT, fontWeight: 500 }}>
        {row.repo || "No repo"}
      </span>
      {row.lanes.map((lane) => (
        <div key={lane.session} style={{ marginLeft: 12, marginTop: 4 }}>
          <span style={{ fontSize: 12, color: "var(--text-primary, #c9d1d9)" }}>
            {lane.agent} · {lane.session} · {lane.status}
            {lane.issue !== null ? ` · issue #${lane.issue}` : ""}
          </span>
          {lane.prs.length > 0 ? (
            <ul
              style={{ margin: "2px 0 0", paddingLeft: 20, listStyle: "none" }}
            >
              {lane.prs.map((pr) => (
                <li key={pr.url}>
                  <PrLink pr={pr} />
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ))}
      {row.prs.map((pr) => (
        <div key={pr.url} style={{ marginLeft: 12, marginTop: 2 }}>
          <PrLink pr={pr} />
        </div>
      ))}
    </div>
  );
}

export default FleetHostLanesSection;
