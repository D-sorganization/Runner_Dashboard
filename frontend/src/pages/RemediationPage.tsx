/* eslint-disable @typescript-eslint/no-explicit-any -- RemediationPage adapts dynamic remediation and workflow-run payloads into the 1:1 RemediationTab contract while #949 retires legacy/App.tsx. */
import React, { useCallback, useEffect, useState } from "react";
import { RemediationTab } from "./RemediationTab";
import { legacyFetch } from "../lib/api";
import { buildPrefilledRemediationUrl } from "./Remediation/remediationPrefill";
import { coerceRemediationProvider } from "../lib/remediationProviders";
import { useProviderRegistry } from "../lib/useProviderRegistry";

interface RemediationContext {
  repository: string;
  workflow_name: string;
  branch: string;
  run_id: string | number;
  failure_reason: string;
  protected_branch: boolean;
  attempts: any[];
}

function normalizeObject(payload: unknown): Record<string, any> {
  return payload && typeof payload === "object"
    ? (payload as Record<string, any>)
    : {};
}

function normalizeArrayPayload(payload: unknown, key: string): any[] | null {
  if (Array.isArray(payload)) return payload;
  if (payload && typeof payload === "object") {
    const response = payload as Record<string, unknown>;
    const value = key === "runs" ? response.workflow_runs ?? response.runs : response[key];
    if (Array.isArray(value)) return value;
  }
  return null;
}

function getJson(url: string, signal?: AbortSignal): Promise<unknown> {
  return legacyFetch(url, { signal }).then((response) => {
    if (!response.ok) throw new Error(url + " HTTP " + response.status);
    return response.json();
  });
}

function parseJsonOrThrow(response: Response, fallback: string): Promise<unknown> {
  return response.json().then((payload: unknown) => {
    if (!response.ok) {
      const detail =
        payload && typeof payload === "object" && "detail" in payload
          ? String((payload as { detail?: unknown }).detail)
          : fallback;
      throw new Error(detail);
    }
    return payload;
  });
}

function buildRemediationContext(run: any): RemediationContext | null {
  if (!run) return null;
  const branch = run.head_branch || "";
  const repository = run.repository && run.repository.name ? run.repository.name : "";
  const workflowName = run.name || run.workflow_name || "CI Standard";
  return {
    repository,
    workflow_name: workflowName,
    branch,
    run_id: run.id,
    failure_reason: workflowName + " failed for " + repository + " on " + branch,
    protected_branch: branch === "main" || branch === "master",
    attempts: [],
  };
}

export function RemediationPage(): React.ReactElement {
  const [config, setConfig] = useState<Record<string, any>>({});
  const [workflows, setWorkflows] = useState<Record<string, any>>({});
  const [runs, setRuns] = useState<any[] | null>(null);
  const [history, setHistory] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const { registry } = useProviderRegistry();
  const [provider, setProvider] = useState("codex_cli");
  const [model, setModel] = useState("");
  const [plan, setPlan] = useState<any>(null);
  const [previewing, setPreviewing] = useState(false);
  // Kept apart from `error` so a background reload cannot erase the reason a
  // requested preview did not render (#5319).
  const [previewError, setPreviewError] = useState<string | null>(null);
  // The agent the user picked, or null while the policy default applies.
  const pickedProvider = React.useRef<string | null>(null);
  const previewVersion = React.useRef(0);
  // Invariant: only a user action or a changed agent voids a preview. A reload
  // that leaves run, agent and model alone must not call this (#5319).
  const invalidatePlan = useCallback((reason: string | null = null) => {
    // A delayed response may outlive a refresh or an edit, even if the user
    // switches back to the original run and agent before it resolves.
    previewVersion.current += 1;
    setPreviewing(false);
    setPlan(null);
    setPreviewError(reason);
  }, []);
  const [dispatchState, setDispatchState] = useState<any>(null);

  // An agent changed by a load, not by the user, voids the preview out loud.
  // User edits invalidate in their own handler, so nothing is pending here.
  const previewPending = previewing || plan !== null;
  const settledProvider = React.useRef(provider);
  useEffect(() => {
    const previous = settledProvider.current;
    settledProvider.current = provider;
    if (previous === provider || !previewPending) return;
    invalidatePlan(
      `Preview discarded: the agent changed from ${previous} to ${provider}. Preview again to use it.`,
    );
  }, [provider, previewPending, invalidatePlan]);

  const load = useCallback(
    (signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      Promise.all([
        getJson("/api/agent-remediation/config", signal),
        getJson("/api/agent-remediation/workflows", signal),
        getJson("/api/agent-remediation/history", signal).catch(() => ({
          history: [],
        })),
        getJson("/api/runs/enriched?per_page=50", signal).catch(() => null),
        getJson("/api/runs?per_page=30", signal).catch(() => null),
      ])
        .then(([configPayload, workflowsPayload, historyPayload, enrichedRuns, rawRuns]) => {
          if (signal?.aborted) return;
          const nextConfig = normalizeObject(configPayload);
          const enriched = normalizeArrayPayload(enrichedRuns, "runs");
          const fallbackRuns = normalizeArrayPayload(rawRuns, "runs");
          setConfig(nextConfig);
          setWorkflows(normalizeObject(workflowsPayload));
          setHistory(normalizeArrayPayload(historyPayload, "history") ?? []);
          // A real empty array is a sample. Missing responses are not.
          setRuns(enriched?.length ? enriched : fallbackRuns ?? enriched);
          setProvider(
            coerceRemediationProvider(
              registry,
              pickedProvider.current ??
                (nextConfig.policy && nextConfig.policy.default_provider
                  ? String(nextConfig.policy.default_provider)
                  : null),
            ),
          );
        })
        .catch((err: unknown) => {
          if (err instanceof DOMException && err.name === "AbortError") return;
          setError(
            err instanceof Error
              ? err.message
              : "Failed to load remediation controls from the dashboard backend.",
          );
        })
        .finally(() => {
          if (!signal?.aborted) setLoading(false);
        });
    },
    [registry],
  );

  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const refresh = useCallback(() => {
    invalidatePlan();
    pickedProvider.current = null;
    load();
  }, [invalidatePlan, load]);

  const saveConfig = useCallback((policy: any) => {
    invalidatePlan();
    setLoading(true);
    return legacyFetch("/api/agent-remediation/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ policy }),
    })
      .then((response) => parseJsonOrThrow(response, "Save failed"))
      .then((payload) => {
        const nextConfig = normalizeObject(payload);
        setConfig(nextConfig);
        pickedProvider.current = null;
        setProvider(
          coerceRemediationProvider(
            registry,
            nextConfig.policy && nextConfig.policy.default_provider
              ? String(nextConfig.policy.default_provider)
              : null,
          ),
        );
        setError(null);
        return nextConfig;
      })
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : "Save failed");
        throw err;
      })
      .finally(() => setLoading(false));
  }, [registry, invalidatePlan]);

  const preview = useCallback(
    (run: any) => {
      const context = buildRemediationContext(run);
      if (!context) {
        setError("Select a failed run before previewing remediation.");
        return;
      }
      const version = ++previewVersion.current;
      setPreviewing(true);
      setPlan(null);
      setPreviewError(null);
      setDispatchState(null);
      legacyFetch("/api/agent-remediation/plan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...context,
          provider_override: provider,
          model_override: model || undefined,
        }),
      })
        .then((response) => parseJsonOrThrow(response, "Preview failed"))
        .then((payload) => {
          if (previewVersion.current !== version) return;
          setPlan(payload);
          setError(null);
        })
        .catch((err: unknown) => {
          if (previewVersion.current !== version) return;
          setPlan(null);
          setPreviewError(err instanceof Error ? err.message : "Preview failed");
        })
        .finally(() => {
          if (previewVersion.current === version) setPreviewing(false);
        });
    },
    [model, provider],
  );

  const dispatch = useCallback(
    (run: any) => {
      const url = buildPrefilledRemediationUrl(run, { provider, model });
      if (typeof window !== "undefined") {
        window.location.assign(url);
      }
    },
    [model, provider],
  );

  return (
    <RemediationTab
      config={config}
      workflows={workflows}
      runs={runs}
      loading={loading || previewing}
      error={previewError ?? error}
      selectedRunId={selectedRunId}
      setSelectedRunId={id => {
        if (id !== selectedRunId) invalidatePlan();
        setSelectedRunId(id);
      }}
      provider={provider}
      setProvider={id => {
        if (id !== provider) {
          invalidatePlan();
          setModel("");
        }
        pickedProvider.current = id;
        setProvider(id);
      }}
      model={model}
      setModel={id => {
        if (id !== model) invalidatePlan();
        setModel(id);
      }}
      plan={plan}
      dispatchState={dispatchState}
      onRefresh={refresh}
      onSaveConfig={saveConfig}
      onPreview={preview}
      onDispatch={dispatch}
      history={history}
      principalName="dashboard"
      registry={registry}
    />
  );
}

export default RemediationPage;
