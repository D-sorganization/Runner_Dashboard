import { Pill } from "../../primitives/Pill";

export type RunnerStatus = "online" | "busy" | "offline";

export interface StatusPillProps {
  count: number;
  label: string;
  onClick?: () => void;
  selected?: boolean;
  status: RunnerStatus;
}

export function StatusPill({ count, label, onClick, selected, status }: StatusPillProps) {
  return (
    <Pill
      aria-pressed={selected}
      className={`status-pill status-pill-${status}${selected ? " status-pill-active" : ""}`}
      onClick={onClick}
      selected={selected}
      style={{
        background: selected ? "var(--ink, var(--text-primary))" : "transparent",
        color: selected ? "var(--sf, var(--bg-secondary))" : "var(--text-primary)",
        border: "1px solid var(--border)", borderRadius: 4,
        minHeight: 44, minWidth: 44, height: "auto", padding: 4,
        justifyContent: "center", flexWrap: "wrap", fontSize: 12, transition: "none",
      }}
    >
      <span className="status-pill-count">
        {count}
      </span>
      <span
        className="status-pill-label"
        title={label}
      >
        {label}
      </span>
    </Pill>
  );
}
