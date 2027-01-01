/* eslint-disable @typescript-eslint/no-explicit-any -- OverviewPage adapts heterogeneous fleet payloads into typed sections. */
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  FleetStatusBanner,
  FleetCapacityTiles,
  FleetHostLanesSection,
  FleetLanesByModelTile,
  FleetProviderUsageSection,
  FleetMachinesSection,
  FleetRunnersSection,
  FleetAlertsSection,
  FleetEventsSection,
  MaintenanceActionModal,
  executeFleetAction,
  FLEET_ACTIONS,
  type FleetRowActionKey,
} from "./Fleet";
import { legacyFetch } from "../lib/api";
import {
  alertContentHash,
  computeFleetAlerts,
  type FleetAlert,
} from "../lib/fleetAlerts";
import { useFleetEvents } from "../hooks/useFleetEvents";
import { tabIdToPath } from "../shell/routing";

interface OverviewState {
  runners: any[];
  runs: any[];
  system: Record<string, any>;
  stats: Record<string, any>;
  queue: Record<string, any>;
  machinesData: { nodes: any[]; cli_inventory?: any };
  watchdog: Record<string, any>;
  deployment: Record<string, any>;
  runnerAudit: { violations?: any[]; last_checked?: string | null; error?: string | null };
  hostLanes: Record<string, any>;
  providerUsage: Record<string, any>;
  driftInfo: { is_drifted?: boolean; summary?: string } | null;
}

const EMPTY_STATE: OverviewState = {
  runners: [],
  runs: [],
  system: {},
  stats: {},
  queue: {},
  machinesData: { nodes: [] },
  watchdog: {},
  deployment: {},
  runnerAudit: { violations: [] },
  hostLanes: {},
  providerUsage: {},
  driftInfo: null,
};

function normalizeArrayPayload(payload: unknown, key: string): any[] {
  if (Array.isArray(payload)) return payload;
  if (payload && typeof payload === "object") {
    const value = (payload as Record<string, unknown>)[key];
    if (Array.isArray(value)) return value;
  }
  return [];
}

function normalizeObjectPayload(payload: unknown): Record<string, any> {
  return payload && typeof payload === "object" ? (payload as Record<string, any>) : {};
}

function normalizeNodesPayload(payload: unknown): { nodes: any[]; cli_inventory?: any } {
  const obj = normalizeObjectPayload(payload);
  return {
    nodes: Array.isArray(obj.nodes) ? obj.nodes : [],
    cli_inventory: obj.cli_inventory ?? null,
  };
}

type OverviewSourceKey = keyof OverviewState | "github";

function applyOverviewPayload(
  prev: OverviewState,
  key: OverviewSourceKey,
  data: unknown,
): OverviewState {
  switch (key) {
    case "runners":
      return { ...prev, runners: normalizeArrayPayload(data, "runners") };
    case "runs":
      return { ...prev, runs: normalizeArrayPayload(data, "runs") };
    case "machinesData":
      return { ...prev, machinesData: normalizeNodesPayload(data) };
    case "stats":
    case "system":
    case "queue":
    case "watchdog":
    case "deployment":
    case "runnerAudit":
    case "hostLanes":
    case "providerUsage":
      return { ...prev, [key]: normalizeObjectPayload(data) };
    case "driftInfo":
      return { ...prev, driftInfo: normalizeObjectPayload(data) };
    default:
      return prev;
  }
}

function telemetryAlert(
  id: "telemetry-degraded" | "github-api",
  level: "warning" | "critical",
  title: string,
  detail: string,
): FleetAlert {
  return { id, level, title, detail, contentHash: alertContentHash({ id, level, title, detail }) };
}


function buildOverviewAlerts(
  state: OverviewState,
  githubStatus: Record<string, any>,
  telemetryError: string | null,
  failedSources: string[] = [],
  isStale: boolean = false,
  runnersLoaded: boolean = false,
  nodesLoaded: boolean = false,
): FleetAlert[] {
  const nodes = Array.isArray(state.machinesData.nodes)
    ? state.machinesData.nodes
    : [];
  const base = computeFleetAlerts({
    machineCount: nodes.length,
    machineOnline: nodes.filter((n: any) => n && n.online).length,
    machineNodes: nodes,
    watchdog: state.watchdog,
    stats: state.stats,
    completedRuns: state.stats.runs_completed || 0,
    runnerAudit: state.runnerAudit,
    runnersLoaded,
    nodesLoaded,
    failedSources,
    isStale,
    error: telemetryError,
  }).alerts;
  const alerts = base.slice();
  if (
    githubStatus.status === "rate_limited" ||
    githubStatus.status === "auth_error"
  ) {
    const isAuthError = githubStatus.status === "auth_error";
    alerts.push(
      telemetryAlert(
        "github-api",
        isAuthError ? "critical" : "warning",
        "GitHub API degraded",
        isAuthError
          ? "Authentication failed. Refresh the dashboard GitHub token before relying on GitHub-backed views."
          : "Rate limited. Cached local runner data may still be shown.",
      ),
    );
  }
  return alerts;
}

/**
 * Deadline for one Overview source. A request that never settles would keep
 * its key in `pendingSources` and pin the banner on "Checking fleet…" forever,
 * so a stall becomes a named failure the banner can report (#5297).
 */
export const OVERVIEW_REQUEST_TIMEOUT_MS = 10_000;

function getJson(
  url: string,
  signal?: AbortSignal,
  timeoutMs: number = OVERVIEW_REQUEST_TIMEOUT_MS,
): Promise<unknown> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const abortFromCaller = () => {
    if (timer !== undefined) clearTimeout(timer);
    controller.abort();
  };
  if (signal?.aborted) {
    controller.abort();
  } else {
    signal?.addEventListener("abort", abortFromCaller, { once: true });
  }

  const request = legacyFetch(url, { signal: controller.signal }).then((response) => {
    if (!response.ok) {
      throw new Error(url + " HTTP " + response.status);
    }
    return response.json();
  });
  const deadline = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => {
      controller.abort();
      reject(new Error(`${url} timed out after ${timeoutMs} ms`));
    }, timeoutMs);
  });

  return Promise.race([request, deadline]).finally(() => {
    if (timer !== undefined) clearTimeout(timer);
    signal?.removeEventListener("abort", abortFromCaller);
  });
}

const OVERVIEW_ENDPOINTS: Array<{ key: OverviewSourceKey; url: string }> = [
  { key: "stats", url: "/api/stats" },
  { key: "runners", url: "/api/runners" },
  { key: "runs", url: "/api/runs?per_page=30" },
  { key: "system", url: "/api/system" },
  { key: "queue", url: "/api/queue" },
  { key: "machinesData", url: "/api/fleet/nodes" },
  { key: "watchdog", url: "/api/watchdog" },
  { key: "deployment", url: "/api/deployment" },
  { key: "runnerAudit", url: "/api/runner-routing-audit" },
  { key: "hostLanes", url: "/api/coordination/host-lanes" },
  { key: "providerUsage", url: "/api/usage" },
  { key: "github", url: "/api/github/status" },
  { key: "driftInfo", url: "/api/deployment/git-drift" },
];

export function OverviewPage({ inventoryOnly = false }: { inventoryOnly?: boolean } = {}): React.ReactElement {
  const navigate = useNavigate();
  const [state, setState] = useState<OverviewState>(EMPTY_STATE);
  const [githubStatus, setGithubStatus] = useState<Record<string, any>>({});
  // Per-source in-flight keys (#5216): one stalled telemetry call must not
  // hold the readiness of sections whose own source has already answered.
  const [pendingSources, setPendingSources] = useState<string[]>(() =>
    OVERVIEW_ENDPOINTS.map((ep) => ep.key),
  );
  const [actionLoading, setActionLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [runnersLoaded, setRunnersLoaded] = useState(false);
  const [nodesLoaded, setNodesLoaded] = useState(false);
  // Positive per-source readiness: the stats-derived readouts must not wait for
  // node telemetry, and a failed stats call must not fabricate a zero (#5297).
  const [statsLoaded, setStatsLoaded] = useState(false);
  const [failedSources, setFailedSources] = useState<string[]>([]);
  const [lastSuccessAt, setLastSuccessAt] = useState<number | null>(null);
  const [ageMinutes, setAgeMinutes] = useState<number>();
  const isStale = (ageMinutes ?? 0) >= 1;

  // Independent error states per section (SC-G2 failure mode isolation)
  const [machinesError, setMachinesError] = useState<string | null>(null);
  const [runnersError, setRunnersError] = useState<string | null>(null);
  const [auditError, setAuditError] = useState<string | null>(null);
  const [hostLanesError, setHostLanesError] = useState<string | null>(null);
  const [providerUsageError, setProviderUsageError] = useState<string | null>(null);

  const {
    events,
    loading: eventsLoading,
    error: eventsError,
    refetch: eventsRefetch,
  } = useFleetEvents();

  useEffect(() => {
    const timer = setInterval(() => {
      if (lastSuccessAt !== null) {
        setAgeMinutes(Math.max(0, Math.floor((Date.now() - lastSuccessAt) / 60_000)));
      }
    }, 5000);
    return () => clearInterval(timer);
  }, [lastSuccessAt]);

  // Support smooth hash scrolling for deep links (#machines, #runners, #alerts, #events)
  useEffect(() => {
    const hash = window.location.hash;
    if (hash && !inventoryOnly) {
      const element = document.getElementById(hash.slice(1));
      if (element) {
        element.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
      }
    }
  }, [inventoryOnly]);

  const [refreshId, refresh] = React.useReducer((id) => id + 1, 0);
  useEffect(() => {
    // Each refresh owns its requests. Cleanup retires the previous batch before
    // the next one starts, even if a source settles after cancellation.
    const controller = new AbortController();
    const { signal } = controller;
    setError(null);
    setFailedSources([]);
    setMachinesError(null);
    setRunnersError(null);
    setAuditError(null);
    setHostLanesError(null);
    setProviderUsageError(null);
    setPendingSources(OVERVIEW_ENDPOINTS.map((ep) => ep.key));

    const failures: string[] = [];
    const coreLoaded = { runners: false, machines: false };

    OVERVIEW_ENDPOINTS.forEach((ep) => {
      getJson(ep.url, signal)
        .then((data) => {
          if (signal.aborted) return;
          if (ep.key === "github") {
            setGithubStatus(normalizeObjectPayload(data));
          } else {
            setState((prev) => applyOverviewPayload(prev, ep.key, data));
          }
          if (ep.key === "runners") {
            setRunnersLoaded(true);
            coreLoaded.runners = true;
          }
          if (ep.key === "machinesData") {
            setNodesLoaded(true);
            coreLoaded.machines = true;
          }
          if (ep.key === "stats") setStatsLoaded(true);
          // Only a core sample refreshes freshness; a late diagnostic must not.
          const isCoreSource = ep.key === "runners" || ep.key === "machinesData";
          if (isCoreSource && coreLoaded.runners && coreLoaded.machines) {
            setLastSuccessAt(Date.now());
            setAgeMinutes(0);
          }
        })
        .catch((err: unknown) => {
          if (signal.aborted) return;
          if (err instanceof DOMException && err.name === "AbortError") return;
          const errMsg = err instanceof Error ? err.message : String(err);
          const formatted = errMsg.includes(ep.url) ? errMsg : `${ep.url}: ${errMsg}`;
          failures.push(formatted);
          setFailedSources(failures.slice());
          setError(failures.join("; "));

          // A failed refresh must not leave the previous sample on screen as
          // current: each readout follows its source's latest outcome (#5297).
          if (ep.key === "runners") setRunnersLoaded(false);
          if (ep.key === "stats") setStatsLoaded(false);

          // Per-section error classification
          if (ep.key === "machinesData") setMachinesError(formatted);
          if (ep.key === "runners") setRunnersError(formatted);
          if (ep.key === "runnerAudit") setAuditError(formatted);
          if (ep.key === "hostLanes") setHostLanesError(formatted);
          if (ep.key === "providerUsage") setProviderUsageError(formatted);
        })
        .finally(() => {
          if (signal.aborted) return;
          setPendingSources((prev) => prev.filter((key) => key !== ep.key));
        });
    });
    return () => controller.abort();
  }, [refreshId]);

  const onFleet = useCallback(
    (action: string) => {
      setActionLoading(true);
      legacyFetch("/api/fleet/control/" + action, { method: "POST" })
        .then((response) => {
          if (!response.ok) throw new Error("fleet control HTTP " + response.status);
        })
        .then(() => refresh())
        .catch((err: unknown) => {
          setError(err instanceof Error ? err.message : "Fleet action failed.");
        })
        .finally(() => setActionLoading(false));
    },
    [refresh],
  );

  const onRunner = useCallback(
    (id: string | number, action: string) => {
      setActionLoading(true);
      legacyFetch("/api/runners/" + id + "/" + action, { method: "POST" })
        .then((response) => {
          if (!response.ok) throw new Error("runner action HTTP " + response.status);
        })
        .then(() => refresh())
        .catch((err: unknown) => {
          setError(err instanceof Error ? err.message : "Runner action failed.");
        })
        .finally(() => setActionLoading(false));
    },
    [refresh],
  );

  const onRefreshAudit = useCallback(() => {
    legacyFetch("/api/runner-routing-audit/refresh", { method: "POST" })
      .then(() => {
        setTimeout(() => {
          getJson("/api/runner-routing-audit")
            .then((data) => {
              setState((prev) => ({
                ...prev,
                runnerAudit: normalizeObjectPayload(data),
              }));
              setAuditError(null);
            })
            .catch((e: unknown) => {
              setAuditError(e instanceof Error ? e.message : "Failed to refresh audit");
            });
        }, 1500);
      })
      .catch((e: unknown) => {
        setAuditError(e instanceof Error ? e.message : "Failed to trigger audit refresh");
      });
  }, []);

  const [modalState, setModalState] = useState<{
    isOpen: boolean;
    target: string;
    actionKey: FleetRowActionKey;
    isMachine: boolean;
  }>({ isOpen: false, target: "", actionKey: "diagnose", isMachine: false });

  const onMaintenanceAction = useCallback(
    (target: string, actionKey: FleetRowActionKey, isMachine: boolean) => {
      setModalState({ isOpen: true, target, actionKey, isMachine });
    },
    [],
  );


  const handleExecuteModalAction = useCallback(
    async (target: string, actionKey: FleetRowActionKey, isMachine: boolean) => {
      const res = await executeFleetAction(target, actionKey, isMachine, legacyFetch);
      if (res.success) {
        refresh();
      }
      return res;
    },
    [refresh],
  );

  const handleOpenStaffConsole = useCallback(
    (target: string, actionKey: FleetRowActionKey, role: string) => {
      setModalState((prev) => ({ ...prev, isOpen: false }));
      const label = FLEET_ACTIONS[actionKey]?.label || actionKey;
      navigate(`/?role=${encodeURIComponent(role)}&prompt=${encodeURIComponent(`[${target}] ${label}`)}`);
    },
    [navigate],
  );

  const onAskMaintenance = useCallback(
    (target: string, prompt: string) => {
      // SC-E6: Route fleet maintenance questions to Staff Console Maintenance role
      navigate(`/?role=maintenance&prompt=${encodeURIComponent(`[${target}] ${prompt}`)}`);
    },
    [navigate],
  );

  const appAlerts = useMemo(
    () =>
      buildOverviewAlerts(
        state,
        githubStatus,
        error,
        failedSources,
        isStale,
        runnersLoaded,
        nodesLoaded,
      ),
    [state, githubStatus, error, failedSources, isStale, runnersLoaded, nodesLoaded],
  );

  const sourcePending = (key: OverviewSourceKey): boolean => pendingSources.includes(key);

  const inventory = (
    <FleetMachinesSection
      nodes={state.machinesData?.nodes || []}
      runners={state.runners}
      runnersUnavailable={!runnersLoaded || !!runnersError}
      loading={sourcePending("machinesData")}
      error={machinesError}
      onRetry={() => refresh()}
      onAskMaintenance={onAskMaintenance}
      onMaintenanceAction={onMaintenanceAction}
    />
  );
  const maintenance = (
    <MaintenanceActionModal
      isOpen={modalState.isOpen}
      target={modalState.target}
      actionKey={modalState.actionKey}
      isMachine={modalState.isMachine}
      onClose={() => setModalState((prev) => ({ ...prev, isOpen: false }))}
      onExecuteAction={handleExecuteModalAction}
      onSuccess={() => refresh()}
      onOpenStaffConsole={handleOpenStaffConsole}
    />
  );
  if (inventoryOnly) {
    return <><a className="inventory-link" href="/fleet">Fleet overview</a>{inventory}{maintenance}</>;
  }

  return (
    <div className="overview-page" style={{ padding: "0.5rem" }}>
      {/* 1. Status Banner: tri-state health honesty (SC-A2) and jump anchors */}
      <FleetStatusBanner
        loading={pendingSources.length > 0}
        runnersLoaded={runnersLoaded}
        statsLoaded={statsLoaded}
        nodesLoaded={nodesLoaded}
        failedSources={failedSources}
        isStale={isStale}
        ageMinutes={ageMinutes}
        error={error}
        runners={state.runners}
        stats={state.stats}
        driftInfo={state.driftInfo}
        onRetry={() => refresh()}
        onOpenDeployment={() => navigate(tabIdToPath("operations") + "#deploy")}
      />

      {/* 1b. Fleet Capacity Tiles: per-computer CPU/GPU/IO/CLI/runner room ranking (#5163) */}
      <FleetCapacityTiles
        nodes={state.machinesData?.nodes || []}
        runners={state.runners}
        cliInventory={state.machinesData?.cli_inventory ?? null}
        loading={sourcePending("machinesData") || sourcePending("runners")}
      />

      {/* 1c. Fleet Host Lanes: host > repo > lane > PR rows with Unattributed work (#5217) */}
      <FleetHostLanesSection
        payload={state.hostLanes}
        loading={sourcePending("hostLanes")}
        error={hostLanesError}
        onRetry={() => refresh()}
      />

      {/* 1c2. Lanes by model: one combined tile grouped by provider (#5675) */}
      <FleetLanesByModelTile
        payload={state.hostLanes}
        loading={sourcePending("hostLanes")}
        error={hostLanesError}
        onRetry={() => refresh()}
      />

      {/* 1d. Provider Usage: 7 subscription provider rows with unknown limits labelled (#5222 slice 11) */}
      <FleetProviderUsageSection
        payload={state.providerUsage}
        loading={sourcePending("providerUsage")}
        error={providerUsageError}
        onRetry={() => refresh()}
      />

      {inventory}

      {/* 3. Runners Section: filter pills, fleet controls, runner list with maintenance */}
      <FleetRunnersSection
        runners={state.runners}
        runs={state.runs}
        loading={sourcePending("runners") || actionLoading}
        error={runnersError}
        onRetry={() => refresh()}
        onFleet={onFleet}
        onRunner={onRunner}
        onAskMaintenance={onAskMaintenance}
        onMaintenanceAction={onMaintenanceAction}
      />

      {/* 4. Alerts & Hosted-Runner Billing Section: active alarms + routing audit */}
      <FleetAlertsSection
        alerts={appAlerts}
        runnerAudit={state.runnerAudit}
        loading={sourcePending("runnerAudit")}
        error={auditError}
        onRefreshAudit={onRefreshAudit}
        onRetry={() => refresh()}
      />

      {/* 5. Event Log Section: durable recent fleet events with severity filters */}
      <div data-testid="overview-events">
        <FleetEventsSection
          events={events}
          loading={eventsLoading}
          error={eventsError}
          onRetry={eventsRefetch}
        />
      </div>

      {maintenance}
    </div>
  );

}

export default OverviewPage;
