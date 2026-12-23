import { operationCount } from "./operationCount";
import React from "react";

export interface OperationsDeploySummary {
  expectedVersion?: string;
  rolloutStatus?: string;
  driftCount?: number;
}

export interface OperationsAdmissionSummary {
  mode?: "running" | "paused" | "draining";
  activeLeases?: number;
  workPlanned?: number;
}

export interface OperationsRunnerHoursSummary {
  desiredRunners?: number;
  onlineRunners?: number;
}

export interface OperationsScheduledWorkflowsSummary {
  totalCount?: number;
}

export interface OperationsDiagnosticsSummary {
  gitDrift?: boolean;
  memoryMb?: number;
}

export interface OperationsStatusBannerProps {
  onJumpToSection?: (sectionId: string) => void;
  deploySummary?: OperationsDeploySummary;
  admissionSummary?: OperationsAdmissionSummary;
  runnerHoursSummary?: OperationsRunnerHoursSummary;
  scheduledWorkflowsSummary?: OperationsScheduledWorkflowsSummary;
  diagnosticsSummary?: OperationsDiagnosticsSummary;
}

export function OperationsStatusBanner({
  onJumpToSection,
  deploySummary,
  admissionSummary,
  runnerHoursSummary,
  scheduledWorkflowsSummary,
  diagnosticsSummary,
}: OperationsStatusBannerProps): React.ReactElement {
  const handleJump = (sectionId: string) => {
    if (onJumpToSection) {
      onJumpToSection(sectionId);
    } else if (typeof window !== "undefined") {
      window.location.hash = `#${sectionId}`;
      const el = document.getElementById(sectionId);
      if (el) el.scrollIntoView();
    }
  };

  const online = operationCount(runnerHoursSummary?.onlineRunners);
  const desired = operationCount(runnerHoursSummary?.desiredRunners);
  const drift = operationCount(deploySummary?.driftCount);
  const shortage = online != null && desired != null ? desired - online : undefined;
  const alerts: [string, string][] = [];
  if (drift != null && drift > 0) alerts.push(["deploy", drift === 1 ? "1 machine needs review" : drift + " machines need review"]);
  if (shortage != null && shortage > 0) alerts.push(["runner-hours", shortage + (shortage === 1 ? " runner short" : " runners short")]);
  if (diagnosticsSummary?.gitDrift) alerts.push(["diagnostics", "Git drift"]);
  const partial = drift == null || shortage == null || diagnosticsSummary?.gitDrift == null;
  const mode = admissionSummary?.mode;

  return (
    <header role="banner" aria-label="Operations Overview and Navigation" className="ops-summary">
      <div>
        <h1>Fleet Operations</h1>
        <p>Deployment rollouts, Conductor admission, runner hours, scheduled workflows, and diagnostics</p>
        {/* Section Jump Links */}
        <nav
          aria-label="Operations sub-sections"
          style={{
            display: "flex",
            flexWrap: "wrap",
            gap: "0.5rem",
          }}
        >
          <button
            type="button"
            onClick={() => handleJump("deploy")}
            style={{
              padding: "0.4rem 0.75rem",
              fontSize: "0.8125rem",
              fontWeight: 500,
              borderRadius: "6px",
              cursor: "pointer",
              background: "var(--bg-tertiary, #21262d)",
              color: "var(--text-secondary, #8b949e)",
              border: "1px solid var(--border-subtle, #30363d)",
            }}
          >
            Deploy & versions
          </button>
          <button
            type="button"
            onClick={() => handleJump("admission")}
            style={{
              padding: "0.4rem 0.75rem",
              fontSize: "0.8125rem",
              fontWeight: 500,
              borderRadius: "6px",
              cursor: "pointer",
              background: "var(--bg-tertiary, #21262d)",
              color: "var(--text-secondary, #8b949e)",
              border: "1px solid var(--border-subtle, #30363d)",
            }}
          >
            Admission (Conductor)
          </button>
          <button
            type="button"
            onClick={() => handleJump("runner-hours")}
            style={{
              padding: "0.4rem 0.75rem",
              fontSize: "0.8125rem",
              fontWeight: 500,
              borderRadius: "6px",
              cursor: "pointer",
              background: "var(--bg-tertiary, #21262d)",
              color: "var(--text-secondary, #8b949e)",
              border: "1px solid var(--border-subtle, #30363d)",
            }}
          >
            Runner hours
          </button>
          <button
            type="button"
            onClick={() => handleJump("scheduled-workflows")}
            style={{
              padding: "0.4rem 0.75rem",
              fontSize: "0.8125rem",
              fontWeight: 500,
              borderRadius: "6px",
              cursor: "pointer",
              background: "var(--bg-tertiary, #21262d)",
              color: "var(--text-secondary, #8b949e)",
              border: "1px solid var(--border-subtle, #30363d)",
            }}
          >
            Scheduled workflows
          </button>
          <button
            type="button"
            onClick={() => handleJump("diagnostics")}
            style={{
              padding: "0.4rem 0.75rem",
              fontSize: "0.8125rem",
              fontWeight: 500,
              borderRadius: "6px",
              cursor: "pointer",
              background: "var(--bg-tertiary, #21262d)",
              color: "var(--text-secondary, #8b949e)",
              border: "1px solid var(--border-subtle, #30363d)",
            }}
          >
            Diagnostics
          </button>
        </nav>
      </div>

      <dl>
        <div><dt>Deploy &amp; versions</dt><dd>{deploySummary?.expectedVersion || "—"}
          {deploySummary?.rolloutStatus && <small>{deploySummary.rolloutStatus}</small>}</dd></div>
        <div><dt>Admission</dt><dd><span data-mode={mode}>{mode ?? "—"}</span>
          {admissionSummary?.activeLeases != null && <small>{admissionSummary.activeLeases} leases</small>}</dd></div>
        <div><dt>Runner hours</dt><dd>{online ?? "—"}/{desired ?? "—"} online</dd></div>
        <div><dt>Scheduled</dt><dd>{scheduledWorkflowsSummary?.totalCount ?? "—"} workflows</dd></div>
        <div><dt>Diagnostics</dt><dd>{diagnosticsSummary?.memoryMb != null
          ? diagnosticsSummary.memoryMb + " MB" : "—"}</dd></div>
      </dl>
      <div className="ops-attention" data-active={alerts.length > 0}>
        <strong role="status" aria-live="polite" aria-atomic="true">
          Attention {partial && !alerts.length ? "unknown" : alerts.length}
        </strong>
        {alerts.map(([id, text]) => (
          <button key={id} type="button" onClick={() => handleJump(id)}>{text}</button>
        ))}
        {partial && <span>Partial report</span>}
      </div>
    </header>
  );
}

export default OperationsStatusBanner;
