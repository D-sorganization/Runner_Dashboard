import { Badge, type BadgeTone } from "../../primitives/Badge";

export interface RunnerCardProps {
  cpuPercent: number | null;
  currentJob?: string | null;
  machine: string;
  name: string;
  onAction?: (action: "drain" | "stop" | "restart") => void;
  ramPercent: number | null;
  status: "online" | "busy" | "offline";
  uptimeSeconds: number | null;
}

function fmtUptime(seconds: number): string {
  if (seconds < 60) return `${Math.floor(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

function MiniBar({ color, label, value }: { color: string; label: string; value: number | null }) {
  if (value === null) return <span>{label} unknown</span>;
  return (
    <div
      aria-label={`${label}: ${Math.round(value)}%`}
      className="mini-bar"
      role="img"
      style={{ display: "flex", alignItems: "center", gap: "4px", flex: "1 1 110px" }}
    >
      {label}
      <span
        className="mini-bar-track"
        style={{
          background: "var(--plate, var(--bg-tertiary))",
          borderRadius: "2px",
          flex: "1",
          height: "4px",
          overflow: "hidden",
        }}
      >
        <span
          className="mini-bar-fill"
          style={{
            background: color,
            borderRadius: "2px",
            display: "block",
            height: "100%",
            width: `${Math.min(100, Math.max(0, value))}%`,
          }}
        />
      </span>
      <span className="mini-bar-label" style={{ color: "var(--text-muted)", fontSize: "12px", minWidth: "24px", textAlign: "right" }}>
        {Math.round(value)}%
      </span>
    </div>
  );
}

export function RunnerCard({
  cpuPercent,
  currentJob,
  machine,
  name,
  onAction,
  ramPercent,
  status,
  uptimeSeconds,
}: RunnerCardProps) {
  const statusText = status === "online" ? "Online" : status === "busy" ? "Busy" : "Offline";
  const statusTone: BadgeTone =
    status === "online" ? "success" : status === "busy" ? "warning" : "danger";

  return (
    <article
      aria-label={`Runner ${name}, ${statusText}`}
      className="runner-card"
      style={{
        marginBottom: "8px",
        padding: "12px",
        position: "relative",
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", marginBottom: "4px" }}>
        <h3 className="runner-name" style={{ fontSize: "14px", fontWeight: 600 }}>
          {name}
        </h3>
        <Badge size="sm" tone={statusTone}>
          {statusText}
        </Badge>
      </div>
      <div className="runner-meta" style={{ color: "var(--text-secondary)", fontSize: "12px", marginBottom: "8px" }}>
        {machine} · {uptimeSeconds === null ? "Uptime unknown" : fmtUptime(uptimeSeconds)}
      </div>
      {currentJob && (
        <div className="runner-job" style={{ color: "var(--accent-blue)", fontSize: "12px", marginBottom: "8px" }}>
          {currentJob}
        </div>
      )}
      <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
        <MiniBar color="var(--series-a, var(--text-primary))" label="CPU" value={cpuPercent} />
        <MiniBar color="var(--series-b, var(--text-primary))" label="RAM" value={ramPercent} />
      </div>
      {onAction && (
        <div className="runner-actions" style={{ marginTop: "10px" }}>
          {(["drain", "stop", "restart"] as const).map((action) => (
            <button
              className={`touch-button touch-button-${action === "restart" ? "primary" : "default"}`}
              data-action={action}
              key={action}
              aria-label={`${action} runner`}
              title={`${action.charAt(0).toUpperCase()}${action.slice(1)} runner`}
              onClick={() => onAction(action)}
              style={{ flex: "1", fontSize: "11px", padding: "4px 0", textTransform: "capitalize" }}
              type="button"
            >
              {action}
            </button>
          ))}
        </div>
      )}
    </article>
  );
}
