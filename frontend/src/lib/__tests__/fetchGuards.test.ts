import { afterEach, describe, expect, it, vi } from "vitest";
import {
  installFetchGuards,
  shouldBypassServiceWorkerCache,
} from "../fetchGuards";
import { resetSessionExpiredEpisode } from "../sessionExpired";

describe("fetchGuards", () => {
  afterEach(() => {
    resetSessionExpiredEpisode();
    vi.restoreAllMocks();
  });

  it("bypasses service-worker cache only for credential API paths", () => {
    expect(shouldBypassServiceWorkerCache("/api/credentials")).toBe(true);
    expect(shouldBypassServiceWorkerCache("/api/credentials/set-key")).toBe(true);
    expect(shouldBypassServiceWorkerCache("/api/credential-status")).toBe(false);
    expect(shouldBypassServiceWorkerCache("/api/runners")).toBe(false);
  });

  it("adds no-store cache options for credential API requests", async () => {
    const fetchImpl = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    const targetWindow = { ...window, fetch: fetchImpl as unknown as typeof fetch };

    installFetchGuards({
      emitSessionExpired: vi.fn(),
      shouldIgnoreUnauthorizedResponse: () => false,
      tryRefreshSession: vi.fn(),
      targetWindow,
    });

    await targetWindow.fetch("/api/credentials/set-key", { method: "POST" });

    expect(fetchImpl).toHaveBeenCalledWith("/api/credentials/set-key", {
      method: "POST",
      cache: "no-store",
    });
  });

  it("silently refreshes and retries once before surfacing session expiry", async () => {
    const fetchImpl = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    const emitSessionExpired = vi.fn();
    const tryRefreshSession = vi.fn().mockResolvedValue(true);
    const targetWindow = { ...window, fetch: fetchImpl as unknown as typeof fetch };

    installFetchGuards({
      emitSessionExpired,
      shouldIgnoreUnauthorizedResponse: () => false,
      tryRefreshSession,
      targetWindow,
    });

    const response = await targetWindow.fetch("/api/runners");

    expect(response.status).toBe(204);
    expect(tryRefreshSession).toHaveBeenCalledTimes(1);
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expect(emitSessionExpired).not.toHaveBeenCalled();
  });

  it("announces session expiry when refresh cannot recover the request", async () => {
    const fetchImpl = vi.fn().mockResolvedValue(new Response(null, { status: 401 }));
    const emitSessionExpired = vi.fn();
    const showToast = vi.fn();
    const targetWindow = { ...window, fetch: fetchImpl as unknown as typeof fetch };

    installFetchGuards({
      emitSessionExpired,
      shouldIgnoreUnauthorizedResponse: () => false,
      tryRefreshSession: vi.fn().mockResolvedValue(false),
      getToaster: () => ({ showToast }),
      targetWindow,
    });

    await targetWindow.fetch("/api/runners");

    expect(showToast).toHaveBeenCalledWith(
      "Your session has expired. Please log in again to continue.",
      expect.objectContaining({ variant: "error", title: "Session expired" }),
    );
    expect(emitSessionExpired).toHaveBeenCalledTimes(1);
  });

  it("deduplicates concurrent/polling 401s and ignores public 200 probes", async () => {
    const fetchImpl = vi.fn().mockImplementation((url: string) =>
      Promise.resolve(new Response(null, { status: ["/api/health", "/api/usage/page-view", "/api/fleet/status"].includes(url) ? 200 : 401 })),
    );
    const emitSessionExpired = vi.fn();
    const showToast = vi.fn();
    const targetWindow = { ...window, fetch: fetchImpl as unknown as typeof fetch };
    installFetchGuards({
      emitSessionExpired,
      shouldIgnoreUnauthorizedResponse: (url) => String(url) === "/api/health",
      tryRefreshSession: vi.fn().mockResolvedValue(false),
      getToaster: () => ({ showToast }),
      targetWindow,
    });
    await Promise.all([targetWindow.fetch("/api/queue"), targetWindow.fetch("/api/events"), targetWindow.fetch("/api/v1/staff/threads")]);
    await targetWindow.fetch("/api/health");
    await targetWindow.fetch("/api/usage/page-view", { method: "POST" });
    await targetWindow.fetch("/api/fleet/status");
    await targetWindow.fetch("/api/queue");
    expect(showToast).toHaveBeenCalledTimes(1);
    expect(emitSessionExpired).toHaveBeenCalledTimes(1);
  });

  it("resets the session-expired episode after authenticated API 200 or refresh success", async () => {
    let authed = false;
    const fetchImpl = vi.fn().mockImplementation(() => Promise.resolve(new Response(null, { status: authed ? 200 : 401 })));
    const emitSessionExpired = vi.fn();
    const showToast = vi.fn();
    const tryRefreshSession = vi.fn().mockResolvedValue(false);
    const targetWindow = { ...window, fetch: fetchImpl as unknown as typeof fetch };
    installFetchGuards({
      emitSessionExpired,
      shouldIgnoreUnauthorizedResponse: (url) => String(url) === "/api/auth/me",
      tryRefreshSession,
      getToaster: () => ({ showToast }),
      targetWindow,
    });
    await targetWindow.fetch("/api/queue");
    await targetWindow.fetch("/api/queue");
    expect(showToast).toHaveBeenCalledTimes(1);
    authed = true;
    await targetWindow.fetch("/api/auth/me");
    authed = false;
    await targetWindow.fetch("/api/queue");
    expect(showToast).toHaveBeenCalledTimes(2);
    tryRefreshSession.mockImplementationOnce(async () => { authed = true; return true; });
    expect((await targetWindow.fetch("/api/queue")).status).toBe(200);
    authed = false;
    await targetWindow.fetch("/api/queue");
    expect(showToast).toHaveBeenCalledTimes(3);
    expect(emitSessionExpired).toHaveBeenCalledTimes(3);
  });
});
