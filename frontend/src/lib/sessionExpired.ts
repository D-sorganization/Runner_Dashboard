export const SESSION_EXPIRED_EVENT = "runner-dashboard:session-expired";

export type SessionExpiredHandler = () => void;

let sessionExpiredNotified = false;
let episodeEpoch = 0;

export function currentSessionEpoch(): number {
  return episodeEpoch;
}

export function isSessionExpiredNotified(): boolean {
  return sessionExpiredNotified;
}

export function markSessionExpiredNotified(): void {
  if (!sessionExpiredNotified) episodeEpoch++;
  sessionExpiredNotified = true;
}

export function resetSessionExpiredEpisode(): void {
  sessionExpiredNotified = false;
}

type RecoveryResponse = Pick<Response, "ok"> & Partial<Pick<Response, "url">>;

export function maybeResetSessionExpiredOnResponse(
  input: RequestInfo | URL,
  response: RecoveryResponse,
  dispatchEpoch: number,
): void {
  // A late success from an older request cannot clear a newer dismissal.
  if (!sessionExpiredNotified || dispatchEpoch !== episodeEpoch) return;
  if (isAuthenticatedRecoveryResponse(input, response)) {
    resetSessionExpiredEpisode();
  }
}

export function subscribeSessionExpired(handler: SessionExpiredHandler): () => void {
  window.addEventListener(SESSION_EXPIRED_EVENT, handler);
  return () => window.removeEventListener(SESSION_EXPIRED_EVENT, handler);
}

export function emitSessionExpired(): void {
  if (sessionExpiredNotified) return;
  markSessionExpiredNotified();
  window.dispatchEvent(new CustomEvent(SESSION_EXPIRED_EVENT));
}

export function requestPathname(input: RequestInfo | URL): string | null {
  try {
    const rawUrl =
      typeof input === "string"
        ? input
        : input instanceof URL
          ? input.toString()
          : input.url;
    const origin = typeof window === "undefined" ? "http://localhost" : window.location.origin;
    const url = new URL(rawUrl, origin);
    if (url.origin !== origin) return null;
    return decodeURIComponent(url.pathname).replace(/\/{2,}/g, "/").replace(/\/$/, "");
  } catch {
    return null;
  }
}

export function shouldIgnoreUnauthorizedResponse(input: RequestInfo | URL): boolean {
  const path = requestPathname(input);
  return path === null || path === "/api/auth/me" || path === "/api/health" || path === "/api/auth/refresh";
}

const AUTH_EXEMPT_RECOVERY_PATHS: ReadonlySet<string> = new Set([
  "/api/health",
  "/api/system",
  "/api/fleet/status",
  "/api/runners",
  "/api/auth/refresh",
  "/api/auth/logout",
  "/api/linear/webhook",
  "/api/linear/webhook/health",
  "/api/remediation/ci-fix/webhook",
  "/api/auth/github",
  "/api/auth/callback",
  "/api/client-errors",
  "/api/usage/page-view",
  "/api/usage/session-telemetry",
]);

// Keep segment boundaries aligned with backend/middleware.py. A peer token
// or a loopback allowance can satisfy these routes without a browser session.
const ALT_AUTH_PREFIXES = [
  "/api/fleet/dispatch/",
  "/api/orchestrator/",
  "/api/credentials/",
  "/api/staff/",
  "/api/coordination/",
  "/api/v1/agent/",
  "/api/priorities/",
  "/api/proposals/",
];

export function isAuthenticatedRecoveryResponse(
  input: RequestInfo | URL,
  response: RecoveryResponse,
  _previouslyRejected?: ReadonlySet<string>,
): boolean {
  if (!response.ok) return false;
  const requested = requestPathname(input);
  if (!requested) return false;
  const path = response.url ? requestPathname(response.url) : requested;
  if (!path?.startsWith("/api/") || AUTH_EXEMPT_RECOVERY_PATHS.has(path)) return false;
  // Append "/" so both exact roots (e.g. "/api/priorities") and nested paths
  // match the trailing-slash prefixes in _ALT_AUTH_EXEMPT_PREFIXES.
  const normalized = path + "/";
  return !ALT_AUTH_PREFIXES.some((prefix) => normalized.startsWith(prefix));
}

const REFRESH_FAILURE_COOLDOWN_MS = 3_000;

let refreshInFlight: Promise<boolean> | null = null;
let refreshFailedAt: number | null = null;

export async function tryRefreshSession(fetchFn: typeof window.fetch = window.fetch): Promise<boolean> {
  if (!refreshInFlight) {
    if (refreshFailedAt !== null && Date.now() - refreshFailedAt < REFRESH_FAILURE_COOLDOWN_MS) {
      return false;
    }

    refreshInFlight = fetchFn("/api/auth/refresh", {
      method: "POST",
      credentials: "include",
      cache: "no-store",
      headers: { "X-Requested-With": "XMLHttpRequest" },
    })
      .then((response) => {
        refreshFailedAt = response.ok ? null : Date.now();
        return response.ok;
      })
      .catch(() => {
        refreshFailedAt = Date.now();
        return false;
      })
      .finally(() => {
        refreshInFlight = null;
      });
  }

  return refreshInFlight;
}

