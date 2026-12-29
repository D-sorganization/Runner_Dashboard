// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiRequest } from "../api";
import { installFetchGuards } from "../fetchGuards";
import {
  emitSessionExpired,
  isAuthenticatedRecoveryResponse,
  resetSessionExpiredEpisode,
  shouldIgnoreUnauthorizedResponse,
  subscribeSessionExpired,
  tryRefreshSession,
} from "../sessionExpired";

afterEach(() => {
  resetSessionExpiredEpisode();
  vi.unstubAllGlobals();
});

function guard(fetchImpl: typeof fetch, refresh = tryRefreshSession) {
  const showToast = vi.fn();
  vi.stubGlobal("fetch", fetchImpl);
  installFetchGuards({
    emitSessionExpired,
    shouldIgnoreUnauthorizedResponse,
    tryRefreshSession: refresh,
    fetchImpl,
    getToaster: () => ({ showToast }),
  });
  return showToast;
}

describe("session recovery", () => {
  it.each([
    "/api/staff/summary",
    "/api/priorities",
    "/api/priorities/list?limit=1",
    "/api/proposals",
    "/api/proposals/42",
  ])("keeps one expiry episode across an anonymous read of %s", async (path) => {
    const showToast = guard(
      async (url) => new Response(null, { status: url === path ? 200 : 401 }),
      async () => false,
    );
    const onExpired = vi.fn();
    const unsubscribe = subscribeSessionExpired(onExpired);
    try {
      await fetch("/api/queue");
      await fetch(path);
      await fetch("/api/queue");
      expect(showToast).toHaveBeenCalledTimes(1);
      expect(onExpired).toHaveBeenCalledTimes(1);
    } finally {
      unsubscribe();
    }
  });

  it("does not treat a previous rejection as proof that a peer read now requires login", () => {
    const path = "/api/staff/summary";
    expect(isAuthenticatedRecoveryResponse(path, { ok: true }, new Set([path]))).toBe(false);
  });

  it.each(["/api/staffing", "/api/prioritiesX", "/api/proposals-old", "/api/auth/me"])(
    "still recognizes authenticated recovery at %s",
    (path) => expect(isAuthenticatedRecoveryResponse(path, { ok: true })).toBe(true),
  );

  it.each([false, true])("announces a retry 401 once after refresh (guard installed: %s)", async (guarded) => {
    const network = vi.fn(async (url: RequestInfo | URL) =>
      new Response(null, { status: url === "/api/auth/refresh" ? 200 : 401 }),
    );
    vi.stubGlobal("fetch", network);
    const showToast = guarded ? guard(network) : undefined;
    const onExpired = vi.fn();
    const unsubscribe = subscribeSessionExpired(onExpired);
    try {
      await expect(apiRequest("/api/queue")).rejects.toMatchObject({ status: 401 });
      expect(onExpired).toHaveBeenCalledTimes(1);
      if (showToast) expect(showToast).toHaveBeenCalledTimes(1);
      expect(network.mock.calls.map(([url]) => url)).toEqual([
        "/api/queue",
        "/api/auth/refresh",
        "/api/queue",
      ]);
    } finally {
      unsubscribe();
    }
  });
});
