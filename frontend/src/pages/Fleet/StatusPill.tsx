import { Pill } from "../../primitives/Pill";

export type RunnerStatus = "online" | "busy" | "offline";

export interface StatusPillProps {
  count: number;
  label: string;
  onClick?: () => void;
  selected?: boolean;
  status: RunnerStatus;
}

const statusColors: Record<RunnerStatus, { bg: string; text: string }> = {
  online: { bg: "var(--badge-success-bg)", text: "var(--badge-success-fg)" },
  busy: { bg: "var(--badge-warning-bg)", text: "var(--badge-warning-fg)" },
  offline: { bg: "var(--badge-danger-bg)", text: "var(--badge-danger-fg)" },
};

export function StatusPill({ count, label, onClick, selected, status }: StatusPillProps) {
  const colors = statusColors[status];
  return (
    <Pill
      aria-pressed={selected}
      className={`status-pill status-pill-${status}${selected ? " status-pill-active" : ""}`}
      onClick={onClick}
      selected={selected}
      style={{
        background: colors.bg,
        border: `1px solid ${selected ? colors.text : "transparent"}`,
        color: colors.text,
        fontSize: "12px",
        // #5246: Pill hard-codes height: 20px, which beat the old minHeight.
        // Override all three so the phone filter row has a real 44px target.
        height: "var(--mobile-hit-target)",
        minHeight: "var(--mobile-hit-target)",
        minWidth: "var(--mobile-hit-target)",
        padding: "0 12px",
      }}
    >
      <span aria-label={`${count} ${label}`} className="status-pill-count">
        {count}
      </span>
      <span className="status-pill-label" style={{ marginLeft: "4px", opacity: 0.85 }}>
        {label}
      </span>
    </Pill>
  );
}
