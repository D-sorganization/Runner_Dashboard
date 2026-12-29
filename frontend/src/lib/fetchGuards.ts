import {
  isSessionExpiredNotified,
  markSessionExpiredNotified,
  maybeResetSessionExpiredOnResponse,
  recordUnauthorizedPath,
  resetSessionExpiredEpisode,
} from "./sessionExpired";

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

// The typed client may receive a final 401 from this guard. It must not
// refresh and replay the same request a second time.
const handledUnauthorized = new WeakSet<Response>();

export function wasUnauthorizedHandled(response: Response): boolean {
  return handledUnauthorized.has(response);
}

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

  targetWindow.fetch = async function guardedFetch(url: FetchInput, fetchOptions?: FetchOptions) {
    const guardedOptions = shouldBypassServiceWorkerCache(url)
      ? { ...(fetchOptions || {}), cache: "no-store" as RequestCache }
      : fetchOptions;
    let resp = await originalFetch(url, guardedOptions);

    if (maybeResetSessionExpiredOnResponse(url, resp)) {
      return resp;
    }

    if (resp.status === 401 && !options.shouldIgnoreUnauthorizedResponse(url)) {
      // eslint-disable-next-line no-console
      console.warn("[auth] 401 Unauthorized from", url);
      if (await options.tryRefreshSession(originalFetch)) {
        resetSessionExpiredEpisode();
        resp = await originalFetch(url, guardedOptions);
        if (resp.status !== 401) return resp;
      }
      recordUnauthorizedPath(url);
      handledUnauthorized.add(resp);
      if (!isSessionExpiredNotified()) {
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
        // Ensure the shared latch is marked even when a test injects a mock emitter.
        markSessionExpiredNotified();
      }
    }

    return resp;
  };

  return originalFetch;
}
