// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiRequest } from "../api";
import { installFetchGuards } from "../fetchGuards";
import {
  emitSessionExpired,
  isAuthenticatedRecoveryResponse,
  isSessionExpiredNotified,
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

describe("expiry episode boundaries", () => {
  it("excludes every alternate authentication prefix in the middleware", () => {
    const middleware = readFileSync("backend/middleware.py", "utf8");
    const block = middleware.match(/_ALT_AUTH_EXEMPT_PREFIXES = \(([\s\S]+?)\n\)/)?.[1] ?? "";
    const prefixes = [...block.matchAll(/"([^"]+)"/g)].map((match) => match[1]);
    expect(prefixes).toHaveLength(8);
    for (const prefix of prefixes) {
      expect(isAuthenticatedRecoveryResponse(prefix + "test", { ok: true }), prefix).toBe(false);
      expect(isAuthenticatedRecoveryResponse(prefix.slice(0, -1) + "X", { ok: true })).toBe(true);
    }
  });

  it.each([
    "/api/%73taff//info",
    "/api//credentials/list",
    "/api/health/",
    "/api/health",
    "/api/auth/refresh",
    "/api/fleet/status",
    "/api/queue%ZZ",
    "https://other.invalid/api/queue",
  ])("cannot infer recovery from %s even after a rejection", (path) => {
    expect(isAuthenticatedRecoveryResponse(path, { ok: true }, new Set([path]))).toBe(false);
  });

  it.each([
    ["/api/queue", "/api/health", false],
    ["/api/health", "/api/queue", true],
    ["/api/queue", "https://other.invalid/api/queue", false],
    ["https://other.invalid/api/queue", "/api/queue", false],
  ] as const)("checks the request origin and final URL for %s → %s", (path, url, expected) => {
    const response = { ok: true, url: new URL(url, location.origin).href };
    expect(isAuthenticatedRecoveryResponse(path, response)).toBe(expected);
  });

  for (const guarded of [true, false]) {
    it.each([401, 403, 503, "throw", 204])(
      `waits for a successful retry (guarded=${guarded}, result=%s)`,
      async (status) => {
        let requests = 0;
        const network = async (input: RequestInfo | URL) => {
          if (input === "/api/auth/refresh") return new Response(null, { status: 200 });
          if (++requests === 1) return new Response(null, { status: 401 });
          if (status === "throw") throw new TypeError("offline");
          return new Response(null, { status: Number(status) });
        };
        if (guarded) guard(network);
        else vi.stubGlobal("fetch", network);
        emitSessionExpired();
        const notify = vi.fn();
        const unsubscribe = subscribeSessionExpired(notify);
        try {
          const result = apiRequest("/api/queue");
          if (status === 204) await result;
          else await expect(result).rejects.toThrow();
          expect(requests).toBe(2);
          expect(notify).not.toHaveBeenCalled();
          expect(isSessionExpiredNotified()).toBe(status !== 204);
        } finally {
          unsubscribe();
        }
      },
    );

    it(`ignores a success dispatched before expiry (guarded=${guarded})`, async () => {
      const network = async () => new Response(null, { status: 204 });
      if (guarded) guard(network);
      else vi.stubGlobal("fetch", network);
      const pending = apiRequest("/api/queue");
      emitSessionExpired();
      await pending;
      expect(isSessionExpiredNotified()).toBe(true);
    });
  }

  it("reports simultaneous failed retries once, even through a response-cloning wrapper", async () => {
    const network = vi.fn(async (url: RequestInfo | URL) =>
      new Response(null, { status: url === "/api/auth/refresh" ? 200 : 401 }),
    );
    const showToast = guard(network);
    const guardedFetch = window.fetch;
    vi.stubGlobal("fetch", async (...args: Parameters<typeof fetch>) => (await guardedFetch(...args)).clone());
    const results = await Promise.allSettled([apiRequest("/api/one"), apiRequest("/api/two")]);
    expect(results.map((r) => r.status)).toEqual(["rejected", "rejected"]);
    expect(network.mock.calls.filter(([url]) => url === "/api/auth/refresh")).toHaveLength(1);
    expect(network).toHaveBeenCalledTimes(5);
    expect(showToast).toHaveBeenCalledTimes(1);
  });
});

it("does not refresh the dashboard or replay another origin's rejected request", async () => {
  const network = vi.fn(async () => new Response(null, { status: 401 }));
  const refresh = vi.fn(async () => true);
  const toast = guard(network, refresh);
  await expect(apiRequest("https://other.invalid/api/queue")).rejects.toMatchObject({ status: 401 });
  expect(refresh).not.toHaveBeenCalled();
  expect(network).toHaveBeenCalledTimes(1);
  expect(toast).not.toHaveBeenCalled();
});
