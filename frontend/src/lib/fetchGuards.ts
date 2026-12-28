import { isAuthenticatedRecoveryResponse, requestPathname } from "./sessionExpired";

type FetchInput = Parameters<typeof fetch>[0];
type FetchOptions = Parameters<typeof fetch>[1];
type ToastHost = {
  showToast: (
    message: string,
    options: { variant: "error"; title: string; dedupeKey?: string },
  ) => void;
};

export const SERVICE_WORKER_CACHE_DENYLIST = [/^\/api\/credentials(?:\/|$)/];
const SESSION_EXPIRED_TOAST_KEY = "session-expired";

function requestUrl(url: FetchInput): string {
  if (typeof url === "string") return url;
  if (url instanceof URL) return url.toString();
  return url.url;
}

export function shouldBypassServiceWorkerCache(url: FetchInput): boolean {
  try {
    const origin = typeof window === "undefined" ? "http://localhost" : window.location.origin;
    const parsed = new URL(requestUrl(url), origin);
    return SERVICE_WORKER_CACHE_DENYLIST.some((pattern) => pattern.test(parsed.pathname));
  } catch {
    return false;
  }
}

export type InstallFetchGuardsOptions = {
  emitSessionExpired: () => void;
  shouldIgnoreUnauthorizedResponse: (url: FetchInput) => boolean;
  tryRefreshSession: (fetchImpl: typeof fetch) => Promise<boolean>;
  fetchImpl?: typeof fetch;
  getToaster?: () => ToastHost | null | undefined;
  targetWindow?: Window & typeof globalThis;
};

/**
 * Installs global fetch guards on `targetWindow.fetch` (#5531).
 * Invariant: emits at most one "Session expired" toast + event per unrecovered
 * expiry episode, resetting only on refresh success or authenticated 2xx API recovery.
 */
export function installFetchGuards(options: InstallFetchGuardsOptions): typeof fetch {
  const targetWindow = options.targetWindow ?? window;
  const originalFetch = options.fetchImpl ?? targetWindow.fetch.bind(targetWindow);
  let sessionExpiredNotified = false;
  const unauthorizedPaths = new Set<string>();
  const resetEpisode = () => {
    sessionExpiredNotified = false;
    unauthorizedPaths.clear();
  };

  targetWindow.fetch = async function guardedFetch(url: FetchInput, fetchOptions?: FetchOptions) {
    const guardedOptions = shouldBypassServiceWorkerCache(url)
      ? { ...(fetchOptions || {}), cache: "no-store" as RequestCache }
      : fetchOptions;
    const resp = await originalFetch(url, guardedOptions);

    if (sessionExpiredNotified && isAuthenticatedRecoveryResponse(url, resp, unauthorizedPaths)) {
      resetEpisode();
      return resp;
    }

    if (resp.status === 401 && !options.shouldIgnoreUnauthorizedResponse(url)) {
      const pathname = requestPathname(url);
      if (pathname) unauthorizedPaths.add(pathname);
      // eslint-disable-next-line no-console
      console.warn("[auth] 401 Unauthorized from", url);
      if (await options.tryRefreshSession(originalFetch)) {
        resetEpisode();
        return originalFetch(url, guardedOptions);
      }
      if (!sessionExpiredNotified) {
        sessionExpiredNotified = true;
        try {
          const toaster = options.getToaster
            ? options.getToaster()
            : ((targetWindow as unknown as { __toaster?: ToastHost }).__toaster);
          toaster?.showToast?.("Your session has expired. Please log in again to continue.", {
            variant: "error",
            title: "Session expired",
            dedupeKey: SESSION_EXPIRED_TOAST_KEY,
          });
        } catch (toastErr) {
          // eslint-disable-next-line no-console
          console.warn("[auth] Failed to emit 401 toast:", toastErr);
        }
        options.emitSessionExpired();
      }
    }

    return resp;
  };

  return originalFetch;
}
