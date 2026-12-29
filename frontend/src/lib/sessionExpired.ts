export const SESSION_EXPIRED_EVENT = "runner-dashboard:session-expired";

export type SessionExpiredHandler = () => void;

let sessionExpiredNotified = false;
const unauthorizedPaths = new Set<string>();

export function isSessionExpiredNotified(): boolean {
  return sessionExpiredNotified;
}

export function markSessionExpiredNotified(): void {
  sessionExpiredNotified = true;
}

export function recordUnauthorizedPath(input: RequestInfo | URL): void {
  const path = requestPathname(input);
  if (path) {
    unauthorizedPaths.add(path);
  }
}

export function resetSessionExpiredEpisode(): void {
  sessionExpiredNotified = false;
  unauthorizedPaths.clear();
}

export function maybeResetSessionExpiredOnResponse(
  input: RequestInfo | URL,
  response: Pick<Response, "ok">,
): boolean {
  if (!sessionExpiredNotified) return false;
  if (!isAuthenticatedRecoveryResponse(input, response, unauthorizedPaths)) return false;
  resetSessionExpiredEpisode();
  return true;
}

export function subscribeSessionExpired(handler: SessionExpiredHandler): () => void {
  window.addEventListener(SESSION_EXPIRED_EVENT, handler);
  return () => window.removeEventListener(SESSION_EXPIRED_EVENT, handler);
}

export function emitSessionExpired(): void {
  if (sessionExpiredNotified) return;
  sessionExpiredNotified = true;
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
    return new URL(rawUrl, origin).pathname;
  } catch {
    return null;
  }
}

export function shouldIgnoreUnauthorizedResponse(input: RequestInfo | URL): boolean {
  const path = requestPathname(input);
  return path === "/api/auth/me" || path === "/api/health" || path === "/api/auth/refresh";
}

const AUTH_EXEMPT_RECOVERY_PATHS: ReadonlySet<string> = new Set([
  "/api/health",
  "/api/system",
  "/api/fleet/status",
  "/api/runners",
  "/api/auth/logout",
  "/api/auth/github",
  "/api/auth/callback",
  "/api/client-errors",
  "/api/usage/page-view",
  "/api/usage/session-telemetry",
]);

/** True iff a 2xx API response proves session recovery (never on unauthenticated probes). */
export function isAuthenticatedRecoveryResponse(
  input: RequestInfo | URL,
  response: Pick<Response, "ok">,
  unauthorizedPaths?: ReadonlySet<string>,
): boolean {
  if (!response.ok) return false;
  const path = requestPathname(input);
  if (!path || !path.startsWith("/api/")) return false;
  // These fleet-peer reads can succeed without an operator session, even
  // after a previous rejection. Match the middleware's segment boundaries.
  if (path.startsWith("/api/staff/") || /^\/api\/(priorities|proposals)(\/|$)/.test(path)) {
    return false;
  }
  return unauthorizedPaths?.has(path) ? true : !AUTH_EXEMPT_RECOVERY_PATHS.has(path);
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

