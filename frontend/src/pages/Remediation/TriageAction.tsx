import type { CSSProperties, MouseEventHandler, ReactElement } from "react";

/**
 * The recommended remediation action (WP-12, #5256).
 *
 * Solid ink with an explicit RECOMMENDED eyebrow, so the primary path is
 * identified by text rather than by colour alone. An unavailable provider
 * keeps the button disabled and says so in text.
 */
export interface TriageActionProps {
  providerLabel: string;
  available: boolean;
  onClick: MouseEventHandler<HTMLButtonElement>;
  dispatching?: boolean;
  disabled?: boolean;
  label?: string;
  ariaLabel?: string;
  dataTestId?: string;
  className?: string;
  style?: CSSProperties;
}

export function TriageAction({
  providerLabel,
  available,
  onClick,
  dispatching = false,
  disabled = false,
  label = "Fix this failed run",
  ariaLabel,
  dataTestId,
  className = "",
  style,
}: TriageActionProps): ReactElement {
  return (
    <button
      type="button"
      aria-label={ariaLabel ?? `Fix this failed run with ${providerLabel}`}
      className={["triage-action", className].filter(Boolean).join(" ")}
      data-testid={dataTestId}
      disabled={disabled || dispatching || !available}
      onClick={onClick}
      style={style}
    >
      <span className="triage-action__eyebrow">Recommended</span>
      <span className="triage-action__label">
        {dispatching ? "Fixing failed run…" : label}
      </span>
      <span className="triage-action__meta">
        {providerLabel}
        {available ? "" : " · Unavailable"}
      </span>
    </button>
  );
}
