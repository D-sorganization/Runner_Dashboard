import React, { useCallback, useEffect, useState } from "react";
import {
  OperationsStatusBanner,
  type OperationsDeploySummary,
  type OperationsAdmissionSummary,
  type OperationsRunnerHoursSummary,
  type OperationsScheduledWorkflowsSummary,
  type OperationsDiagnosticsSummary,
} from "./OperationsStatusBanner";
import { OperationsDeploySection, type DeploymentStateData } from "./OperationsDeploySection";
import { OperationsAdmissionSection, type QueueStatus } from "./OperationsAdmissionSection";
import { OperationsRunnerHoursSection, type RunnerScheduleData } from "./OperationsRunnerHoursSection";
import { OperationsScheduledWorkflowsSection, type ScheduledWorkflowsData } from "./OperationsScheduledWorkflowsSection";
import { OperationsDiagnosticsSection, type DiagnosticsSummary } from "./OperationsDiagnosticsSection";
import { OperationsCiMetricsSection } from "./OperationsCiMetricsSection";
import { OperationsLocalToolsSubsection } from "./OperationsLocalToolsSubsection";
import "./OperationsPage.css";

const CI_METRICS_PANEL_ENABLED =
  (import.meta.env as Record<string, string | undefined>).VITE_CI_METRICS_PANEL_ENABLED !== "false";

export function OperationsPage(): React.ReactElement {
  const [deploySummary, setDeploySummary] = useState<OperationsDeploySummary | undefined>();
  const [admissionSummary, setAdmissionSummary] = useState<OperationsAdmissionSummary | undefined>();
  const [runnerHoursSummary, setRunnerHoursSummary] = useState<OperationsRunnerHoursSummary | undefined>();
  const [scheduledWorkflowsSummary, setScheduledWorkflowsSummary] = useState<OperationsScheduledWorkflowsSummary | undefined>();
  const [diagnosticsSummary, setDiagnosticsSummary] = useState<OperationsDiagnosticsSummary | undefined>();

  // Smooth scroll to section when hash is set
  const scrollToHash = (hashStr?: string) => {
    const target = (hashStr || (typeof window !== "undefined" ? window.location.hash : "")).replace(/^#/, "");
    if (target && typeof document !== "undefined") {
      const el = document.getElementById(target);
      if (el) {
        el.tabIndex = -1;
        el.focus({ preventScroll: true });
        el.scrollIntoView({ behavior: window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches ? "instant" : "smooth" });
      }
    }
  };

  useEffect(() => {
    scrollToHash();
    const handleHashChange = () => scrollToHash();
    window.addEventListener("hashchange", handleHashChange);
    return () => window.removeEventListener("hashchange", handleHashChange);
  }, []);

  const handleJumpToSection = (sectionId: string) => {
    if (typeof window !== "undefined") {
      if (window.location.hash === `#${sectionId}`) scrollToHash(sectionId);
      else window.location.hash = `#${sectionId}`;
    }
  };

  // Stable handlers: each section's loader depends on its callback, so a new
  // function per render refetched every section on every summary update.
  const handleDeployDataChange = useCallback((data: DeploymentStateData | null) => {
    if (!data) return setDeploySummary(undefined);
    setDeploySummary({
      expectedVersion: data.expected_version,
      rolloutStatus: data.rollout_state?.status,
      driftCount: data.rollout_state?.machines_attention,
    });
  }, []);

  const handleAdmissionStatusChange = useCallback((status: QueueStatus | null) => {
    if (!status) return setAdmissionSummary(undefined);
    setAdmissionSummary({
      mode: status.mode,
      activeLeases: status.active_leases,
      workPlanned: status.work?.planned,
    });
  }, []);

  const handleRunnerHoursChange = useCallback((data: RunnerScheduleData) => {
    if (data.state?.available === false || data.state?.error) return setRunnerHoursSummary(undefined);
    setRunnerHoursSummary({
      desiredRunners: data.state?.desired ?? undefined,
      onlineRunners: data.state?.online ?? undefined,
    });
  }, []);

  const handleScheduledWorkflowsChange = useCallback((data: ScheduledWorkflowsData) => {
    setScheduledWorkflowsSummary({
      totalCount: data.scheduled_workflow_count ?? data.repositories?.reduce(
        (acc, r) => acc + (r.scheduled_workflow_count || r.workflows?.length || 0),
        0,
      ),
    });
  }, []);

  const handleDiagnosticsChange = useCallback((data: DiagnosticsSummary | null) => {
    if (!data) return setDiagnosticsSummary(undefined);
    setDiagnosticsSummary({
      gitDrift: data.is_drifted,
      memoryMb: data.dashboard_memory_mb,
    });
  }, []);

  return (
    <div
      className="operations-page"
      style={{
        maxWidth: "1400px",
        margin: "0 auto",
        padding: "1rem",
        color: "var(--text-primary, #c9d1d9)",
      }}
    >
      <OperationsStatusBanner
        onJumpToSection={handleJumpToSection}
        deploySummary={deploySummary}
        admissionSummary={admissionSummary}
        runnerHoursSummary={runnerHoursSummary}
        scheduledWorkflowsSummary={scheduledWorkflowsSummary}
        diagnosticsSummary={diagnosticsSummary}
      />

      <OperationsDeploySection onDeployDataChange={handleDeployDataChange} />

      <OperationsAdmissionSection onStatusChange={handleAdmissionStatusChange} />

      <OperationsRunnerHoursSection onDataChange={handleRunnerHoursChange} />

      {CI_METRICS_PANEL_ENABLED && <OperationsCiMetricsSection />}

      <OperationsScheduledWorkflowsSection onDataChange={handleScheduledWorkflowsChange} />

      <OperationsDiagnosticsSection onSummaryChange={handleDiagnosticsChange} />

      <OperationsLocalToolsSubsection />
    </div>
  );
}

export default OperationsPage;
