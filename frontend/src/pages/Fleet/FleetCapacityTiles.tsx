import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import "./phone.css";
import { Badge } from "../../primitives/Badge";
import {
  extractHostCapacity,
  formatCliSessionsSummary,
  formatReadingAge,
  IO_DANGER_THRESHOLD,
  IO_WARN_THRESHOLD,
  rankFleetCapacity,
  type CapacityHealthLevel,
  type CliInventorySummary,
  type HostCapacityTile,
  type RunnerRow,
} from "./fleetCapacity";
import type { MachineNode } from "./FleetMachinesSection";

export interface FleetCapacityTilesProps {
  nodes: Array<MachineNode & { system?: Record<string, unknown> }>;
  runners?: RunnerRow[];
  cliInventory?: CliInventorySummary | null;
  loading?: boolean;
  nowMs?: number;
}

const HEALTH_TONE: Record<CapacityHealthLevel, "success" | "warning" | "danger" | "neutral"> = {
  green: "success",
  amber: "warning",
  red: "danger",
  unknown: "neutral",
  offline: "danger",
};

function barColor(pct: number | null, kind: "default" | "io" = "default"): string {
  if (pct === null) return "var(--text-muted, #8b949e)";
  if (kind === "io") {
    if (pct >= IO_DANGER_THRESHOLD) return "var(--accent-red, #f85149)";
    if (pct >= IO_WARN_THRESHOLD) return "var(--accent-orange, #d29922)";
    return "var(--accent-green, #3fb950)";
  }
  if (pct >= 85) return "var(--accent-red, #f85149)";
  if (pct >= 65) return "var(--accent-orange, #d29922)";
  return "var(--accent-green, #3fb950)";
}

function DetailLabel({ label, detail }: { label: string; detail?: string }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const [below, setBelow] = useState(false);
  const root = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (!open) return;
    function outside(event: PointerEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open]);
  return (
    <span ref={root} className="capacity-label" style={{ color: "var(--text-muted)", fontWeight: 500 }}>
      {label}
      {detail && <button type="button" aria-label={label + " details"} aria-expanded={open}
        aria-describedby={open ? id : undefined} onClick={event => {
          setBelow(event.currentTarget.getBoundingClientRect().top < 180);
          setOpen(!open);
        }}
        onBlur={() => setOpen(false)} onKeyDown={e => { if (e.key === "Escape") setOpen(false); }}>
        ⓘ
      </button>}
      {open && <span id={id} role="tooltip" data-below={below}>{detail}</span>}
    </span>
  );
}

function MetricBarRow({
  label,
  valueText,
  percent,
  title,
  muted = false,
  kind = "default",
}: {
  label: string;
  valueText: string;
  percent: number | null;
  title?: string;
  muted?: boolean;
  kind?: "default" | "io";
}) {
  const widthPct = percent === null ? 0 : Math.max(0, Math.min(100, percent));
  return (
    <div style={{ marginBottom: 8 }} title={title}>
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "baseline",
          fontSize: 12,
          marginBottom: 3,
        }}
      >
        <DetailLabel label={label} detail={title} />
        <span
          style={{
            color: muted ? "var(--text-muted, #8b949e)" : "var(--text-primary, #c9d1d9)",
            fontWeight: muted ? 500 : 600,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {valueText}
        </span>
      </div>
      <div
        style={{
          height: 6,
          borderRadius: 999,
          background:
            percent === null
              ? "repeating-linear-gradient(45deg, transparent, transparent 4px, rgba(139,148,158,0.18) 4px, rgba(139,148,158,0.18) 8px)"
              : "var(--bg-tertiary, rgba(139, 148, 158, 0.16))",
          border: percent === null ? "1px dashed var(--border, #30363d)" : "none",
          overflow: "hidden",
        }}
      >
        {percent !== null ? (
          <div
            style={{
              width: `${widthPct}%`,
              height: "100%",
              borderRadius: 999,
              background: barColor(percent, kind),
              transition: "width 0.25s ease",
            }}
          />
        ) : null}
      </div>
    </div>
  );
}

function TileCard({ tile, rank }: { tile: HostCapacityTile; rank: number }) {
  const gpuText = tile.gpu.label;
  const gpuPercent = tile.gpu.kind === "reading" ? tile.gpu.percent : null;
  const runnerText =
    tile.runners.busy !== null && tile.runners.online !== null
      ? `${tile.runners.busy}/${tile.runners.online}${tile.runners.cap !== null ? ` (cap ${tile.runners.cap})` : ""}`
      : "Unknown";
  const cliText = formatCliSessionsSummary(tile.cliSessions, tile.manualCliSessions);
  const cliAllUnknown = tile.cliSessions === null && tile.manualCliSessions === null;

  return (
    <article
      aria-label={`${tile.name} capacity tile`}
      style={{
        border: "1px solid var(--border, #30363d)",
        borderRadius: 10,
        background: "var(--bg-primary, #0d1117)",
        padding: "14px 16px",
        display: "flex",
        flexDirection: "column",
        justifyContent: "space-between",
        gap: 10,
        opacity: tile.online ? 1 : 0.78,
      }}
    >
      <div>
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: 8,
            marginBottom: 4,
          }}
        >
          <div style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 0 }}>
            <span
              style={{
                fontSize: 11,
                fontWeight: 700,
                color: "var(--text-muted, #8b949e)",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              #{rank}
            </span>
            <h3
              style={{
                margin: 0,
                fontSize: 15,
                fontWeight: 600,
                color: "var(--text-primary, #c9d1d9)",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {tile.name}
            </h3>
          </div>
          <Badge tone={HEALTH_TONE[tile.healthLevel]} size="sm">
            {tile.healthLevel}
          </Badge>
        </div>

        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            fontSize: 11,
            color: "var(--text-muted, #8b949e)",
            marginBottom: 12,
          }}
        >
          <span>
            {tile.headroomScore !== null ? `${tile.headroomScore}% room` : "Room unknown"}
          </span>
          <span>{formatReadingAge(tile.readingAgeSec, tile.online)}</span>
        </div>

        <MetricBarRow
          label="CPU"
          valueText={tile.cpuPercent !== null ? `${Math.round(tile.cpuPercent)}%` : "Unknown"}
          percent={tile.cpuPercent}
          muted={tile.cpuPercent === null}
        />
        <MetricBarRow
          label="Memory"
          valueText={tile.memoryPercent !== null ? `${Math.round(tile.memoryPercent)}%` : "Unknown"}
          percent={tile.memoryPercent}
          muted={tile.memoryPercent === null}
        />
        <MetricBarRow
          label="IO Pressure"
          valueText={
            tile.ioPressurePercent !== null ? `${tile.ioPressurePercent.toFixed(1)}%` : "Unknown"
          }
          percent={tile.ioPressurePercent}
          muted={tile.ioPressurePercent === null}
          kind="io"
        />
        <MetricBarRow
          label="GPU"
          valueText={gpuText}
          percent={gpuPercent}
          title={tile.gpu.detail}
          muted={tile.gpu.kind !== "reading"}
        />
      </div>

      <div
        style={{
          borderTop: "1px solid var(--border-subtle, rgba(240, 246, 252, 0.08))",
          paddingTop: 10,
          display: "flex",
          flexDirection: "column",
          gap: 6,
          fontSize: 12,
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", gap: 8 }}>
          <span style={{ color: "var(--text-muted, #8b949e)" }}>Runners (busy/on)</span>
          <strong style={{ color: "var(--text-primary, #c9d1d9)", fontVariantNumeric: "tabular-nums" }}>
            {runnerText}
          </strong>
        </div>
        <div style={{ display: "flex", justifyContent: "space-between", gap: 8 }} title={tile.cliDetail}>
          <DetailLabel label="CLI sessions" detail={tile.cliDetail} />
          <strong
            style={{
              color: cliAllUnknown
                ? "var(--text-muted, #8b949e)"
                : "var(--text-primary, #c9d1d9)",
              fontWeight: cliAllUnknown ? 500 : 600,
              fontVariantNumeric: "tabular-nums",
              textAlign: "right",
            }}
          >
            {cliText}
          </strong>
        </div>
        <div
          style={{
            marginTop: 2,
            padding: "5px 8px",
            borderRadius: 6,
            background: "var(--bg-secondary, #161b22)",
            fontSize: 11,
            color: "var(--text-muted, #8b949e)",
            display: "flex",
            justifyContent: "space-between",
            gap: 8,
          }}
        >
          <span>Limit</span>
          <span style={{ color: "var(--text-primary, #c9d1d9)", fontWeight: 500 }}>
            {tile.limitingFactor}
          </span>
        </div>
      </div>
    </article>
  );
}

export const FleetCapacityTiles: React.FC<FleetCapacityTilesProps> = ({
  nodes,
  runners = [],
  cliInventory = null,
  loading = false,
  nowMs,
}) => {
  const rankedTiles = useMemo(() => {
    const extracted = nodes.map((node) =>
      extractHostCapacity(node, runners, cliInventory, nowMs),
    );
    return rankFleetCapacity(extracted);
  }, [nodes, runners, cliInventory, nowMs]);

  if (loading && rankedTiles.length === 0) {
    return null;
  }

  return (
    <section
      id="fleet-capacity"
      aria-label="Fleet Capacity"
      className="section section--stacked fleet-capacity-section"
      style={{
        border: "1px solid var(--border, #30363d)",
        borderRadius: 10,
        background: "var(--bg-secondary, #161b22)",
        padding: "16px 20px",
        marginBottom: 16,
      }}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "baseline",
          flexWrap: "wrap",
          gap: 8,
          marginBottom: 12,
        }}
      >
        <div>
          <h2 style={{ fontSize: 16, fontWeight: 600, color: "var(--text-primary, #c9d1d9)", margin: 0 }}>
            Fleet Capacity &amp; Headroom
          </h2>
          <span style={{ fontSize: 12, color: "var(--text-muted, #8b949e)" }}>
            Ranked by available room · unknown or offline metrics never count as free capacity
          </span>
        </div>
      </div>

      {/* Capacity ranking strip */}
      <div
        role="list"
        aria-label="Capacity ranking"
        style={{
          display: "flex",
          flexWrap: "wrap",
          gap: 8,
          marginBottom: 14,
        }}
      >
        {rankedTiles.map((tile, idx) => (
          <div
            key={tile.name}
            role="listitem"
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 6,
              padding: "6px 10px",
              borderRadius: 999,
              border: "1px solid var(--border, #30363d)",
              background: "var(--bg-primary, #0d1117)",
              fontSize: 12,
            }}
          >
            <strong style={{ color: "var(--text-primary, #c9d1d9)" }}>
              #{idx + 1} {tile.name}
            </strong>
            <Badge
              tone={
                tile.headroomScore !== null
                  ? HEALTH_TONE[tile.healthLevel]
                  : tile.online
                    ? "neutral"
                    : "danger"
              }
              size="sm"
            >
              {tile.headroomScore !== null ? `${tile.headroomScore}% room` : tile.online ? "Unknown" : "Offline"}
            </Badge>
            <span style={{ color: "var(--text-muted, #8b949e)" }}>{tile.limitingFactor}</span>
          </div>
        ))}
      </div>

      {/* Per-computer tiles */}
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
          gap: 12,
        }}
      >
        {rankedTiles.map((tile, idx) => (
          <TileCard key={tile.name} tile={tile} rank={idx + 1} />
        ))}
      </div>
    </section>
  );
};
