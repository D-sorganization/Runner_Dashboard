/**
 * Typed API client for the Runner Dashboard backend (issue #376).
 *
 * Wraps fetch() with:
 * - AbortController plumbing (via signal option)
 * - Typed request/response shapes from api-compat.ts (stable client aliases)
 * - Structured typed errors (ApiClientError) surfacing 4xx/5xx
 * - X-Requested-With header on every request (CSRF protection)
 *
 * Usage:
 *   const runs = await api.runs.list({ per_page: 30 });
 *   const queue = await api.queue.get({ signal: controller.signal });
 */

import type {
  ApiError,
  RunsResponse,
  QueueResponse,
  QueueDiagnoseResponse,
  RunnersResponse,
  FleetStatusResponse,
  ProvidersResponse,
  DispatchRequest,
  DispatchResponse,
  CancelWorkflowRequest,
  UserMe,
  StatsResponse,
  UsageResponse,
} from "./api-compat";

// Re-export types so consumers can import from a single location.
export type {
  ApiError,
  RunsResponse,
  WorkflowRun,
  QueueResponse,
  QueueDiagnoseResponse,
  RunnersResponse,
  FleetStatusResponse,
  ProvidersResponse,
  ProviderAvailability,
  DispatchRequest,
  DispatchResponse,
  CancelWorkflowRequest,
  UserMe,
  StatsResponse,
  UsageResponse,
} from "./api-compat";
import type { EventsResponse } from "./fleetEvents";
import { sessionGuard, type GuardedInit } from "./fetchGuards";
import { fetchWithBrowserCsrf } from "./browserCsrf";
import {
  emitSessionExpired,
  maybeResetSessionExpiredOnResponse,
  currentSessionEpoch,
  shouldIgnoreUnauthorizedResponse,
  tryRefreshSession,
} from "./sessionExpired";

// Re-export the events feed type so consumers import from a single location.
export type { EventsResponse, FleetEvent } from "./fleetEvents";

// ── Error type ────────────────────────────────────────────────────────────────

export class ApiClientError extends Error {
  constructor(
    public readonly status: number,
    public readonly detail: unknown,
    public readonly url: string,
  ) {
    super(`API ${status} — ${formatApiErrorDetail(detail)} (${url})`);
    this.name = "ApiClientError";
  }
}

/** FastAPI often returns ``detail`` as a dict (e.g. staff dispatch 409 with ``message``). */
export function formatApiErrorDetail(detail: unknown): string {
  if (typeof detail === "string") {
    return detail;
  }
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (item && typeof item === "object" && "msg" in item && typeof (item as { msg: unknown }).msg === "string") {
          return (item as { msg: string }).msg;
        }
        return JSON.stringify(item);
      })
      .join("; ");
  }
  if (detail && typeof detail === "object") {
    const obj = detail as { message?: unknown; reason?: unknown; code?: unknown };
    if (typeof obj.message === "string") {
      return obj.message;
    }
    if (typeof obj.reason === "string") {
      return obj.reason;
    }
    if (typeof obj.code === "string") {
      return obj.code;
    }
    try {
      return JSON.stringify(detail);
    } catch {
      return "Request failed";
    }
  }
  return "Request failed";
}

// ── Base fetch helper ─────────────────────────────────────────────────────────

interface FetchOptions {
  signal?: AbortSignal;
  body?: unknown;
  method?: string;
  headers?: Record<string, string>;
}

const DEFAULT_HEADERS: Record<string, string> = {
  "X-Requested-With": "XMLHttpRequest",
};

async function request<T>(
  url: string,
  { signal, body, method = body !== undefined ? "POST" : "GET", headers = {} }: FetchOptions = {},
): Promise<T> {
  const tracking = { handled: false };
  const init: GuardedInit = {
    [sessionGuard]: tracking,
    method,
    signal,
    headers: {
      ...DEFAULT_HEADERS,
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      ...headers,
    },
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  };

  const epoch = currentSessionEpoch();
  let resp = await fetchWithBrowserCsrf(url, init);

  if (
    resp.status === 401 &&
    !tracking.handled &&
    !shouldIgnoreUnauthorizedResponse(url)
  ) {
    const refreshed = await tryRefreshSession();
    if (refreshed) {
      resp = await fetchWithBrowserCsrf(url, init);
    }
    if (resp.status === 401) {
      emitSessionExpired();
    }
  }

  if (!tracking.handled) maybeResetSessionExpiredOnResponse(url, resp, epoch);

  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const errBody = (await resp.json()) as ApiError & { error?: { message?: string } };
      if (errBody?.error?.message) {
        detail = errBody.error.message;
      } else if (errBody?.detail !== undefined && errBody?.detail !== null) {
        detail = errBody.detail;
      }
    } catch {
      // Non-JSON error body — use status text
    }
    throw new ApiClientError(resp.status, detail, url);
  }

  // 204 No Content — return empty object as T
  if (resp.status === 204) {
    return {} as T;
  }

  return resp.json() as Promise<T>;
}

// ── Migration bridge (issue #829) ──────────────────────────────────────────────

/**
 * Typed request helper, exported for callers that can adopt the structured
 * `ApiClientError` / parsed-JSON contract directly. This is the same code path
 * the `api` surface below uses, so every consumer shares one fetch wrapper
 * (CSRF header + structured errors).
 */
export function apiRequest<T>(url: string, options: FetchOptions = {}): Promise<T> {
  return request<T>(url, options);
}

/**
 * Drop-in replacement for the native `fetch()` used by the hand-rolled calls in
 * `legacy/App.tsx` (issue #829). It keeps the native fetch contract — it
 * returns the raw `Response` so the existing `.then(r => r.json())` and
 * `r.ok` chains in the legacy file keep working untouched (restructuring those
 * chains is decomposition #836, deliberately out of scope here) — while
 * guaranteeing the `X-Requested-With: XMLHttpRequest` CSRF sentinel header the
 * backend enforces on every state-changing `/api/*` request
 * (backend/middleware.py::csrf_check). Several legacy POST/PUT/DELETE/PATCH
 * calls previously omitted that header and were silently 403-ing.
 *
 * A caller-supplied `X-Requested-With` (or any other header) is preserved;
 * the sentinel is only added when absent. Header casing is normalised so a
 * caller can never accidentally send two `X-Requested-With` variants.
 */
export function legacyFetch(url: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers ?? {});
  if (!headers.has("X-Requested-With")) {
    headers.set("X-Requested-With", DEFAULT_HEADERS["X-Requested-With"]);
  }
  return fetchWithBrowserCsrf(url, { ...init, headers });
}

// ── API surface ───────────────────────────────────────────────────────────────

interface ListRunsParams {
  per_page?: number;
  repo?: string;
  signal?: AbortSignal;
}

interface ListQueueParams {
  signal?: AbortSignal;
}

interface CancelRunParams {
  repo: string;
  run_id: number | string;
  signal?: AbortSignal;
}

interface RerunParams {
  repo: string;
  run_id: number;
  signal?: AbortSignal;
}

export const api = {
  // ── Runs ──────────────────────────────────────────────────────────────────
  runs: {
    list({ per_page = 30, signal }: ListRunsParams = {}): Promise<RunsResponse> {
      const params = new URLSearchParams({ per_page: String(per_page) });
      return request<RunsResponse>(`/api/runs?${params}`, { signal });
    },
    cancel({ repo, run_id, signal }: CancelRunParams): Promise<void> {
      return request<void>(`/api/runs/${encodeURIComponent(repo)}/cancel/${run_id}`, {
        method: "POST",
        signal,
      });
    },
    rerun({ repo, run_id, signal }: RerunParams): Promise<void> {
      return request<void>(`/api/runs/${encodeURIComponent(repo)}/rerun/${run_id}`, {
        method: "POST",
        signal,
      });
    },
  },

  // ── Queue ─────────────────────────────────────────────────────────────────
  queue: {
    get({ signal }: ListQueueParams = {}): Promise<QueueResponse> {
      return request<QueueResponse>("/api/queue", { signal });
    },
    diagnose({ signal }: { signal?: AbortSignal } = {}): Promise<QueueDiagnoseResponse> {
      return request<QueueDiagnoseResponse>("/api/queue/diagnose", { signal });
    },
    cancelWorkflow(
      body: CancelWorkflowRequest,
      { signal }: { signal?: AbortSignal } = {},
    ): Promise<void> {
      return request<void>("/api/queue/cancel-workflow", { body, signal });
    },
  },

  // ── Runners ───────────────────────────────────────────────────────────────
  runners: {
    list({ signal }: { signal?: AbortSignal } = {}): Promise<RunnersResponse> {
      return request<RunnersResponse>("/api/runners", { signal });
    },
  },

  // ── Fleet ─────────────────────────────────────────────────────────────────
  fleet: {
    status({ signal }: { signal?: AbortSignal } = {}): Promise<FleetStatusResponse> {
      return request<FleetStatusResponse>("/api/fleet/status", { signal });
    },
  },

  // ── Events (issue #863) ────────────────────────────────────────────────────
  events: {
    list({ limit = 200, signal }: { limit?: number; signal?: AbortSignal } = {}): Promise<EventsResponse> {
      const params = new URLSearchParams({ limit: String(limit) });
      return request<EventsResponse>(`/api/events?${params}`, { signal });
    },
  },

  // ── Agent Remediation ─────────────────────────────────────────────────────
  agentRemediation: {
    providers({ signal }: { signal?: AbortSignal } = {}): Promise<ProvidersResponse> {
      // Correct endpoint: /api/agents/providers (issue #376 — fixes drift from /api/agent-remediation/providers)
      return request<ProvidersResponse>("/api/agents/providers", { signal });
    },
    dispatch(
      body: DispatchRequest,
      { signal }: { signal?: AbortSignal } = {},
    ): Promise<DispatchResponse> {
      return request<DispatchResponse>("/api/agent-remediation/dispatch", { body, signal });
    },
  },

  // ── Auth ──────────────────────────────────────────────────────────────────
  auth: {
    me({ signal }: { signal?: AbortSignal } = {}): Promise<UserMe> {
      return request<UserMe>("/api/auth/me", { signal });
    },
  },

  // ── Stats ─────────────────────────────────────────────────────────────────
  stats: {
    get({ signal }: { signal?: AbortSignal } = {}): Promise<StatsResponse> {
      return request<StatsResponse>("/api/stats", { signal });
    },
  },

  // ── Usage ─────────────────────────────────────────────────────────────────
  usage: {
    get({ signal }: { signal?: AbortSignal } = {}): Promise<UsageResponse> {
      return request<UsageResponse>("/api/usage", { signal });
    },
  },
} as const;
