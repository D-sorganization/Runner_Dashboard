// @vitest-environment jsdom
/**
 * useBarbStatus.test.ts — read-only Barb authority status polling (#5172,
 * slice 2709; RM#2818 / ADR 0008). No auto-promotion: GET only.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import {
  BARB_STATUS_ENDPOINT,
  parseBarbStatusPayload,
  useBarbStatus,
} from "../useBarbStatus";

describe("parseBarbStatusPayload (fail-closed, never throws)", () => {
  it.each([
    {
      name: "parses healthy primary with missing rpo_scope as fail-safe null",
      raw: { role: "primary", degraded: false, fenced: false },
      expected: { role: "primary", degraded: false, fenced: false, rpo_scope: null },
    },
    {
      name: "parses degraded primary with null rpo_scope",
      raw: { role: "primary", degraded: true, fenced: false, rpo_scope: null },
      expected: { role: "primary", degraded: true, fenced: false, rpo_scope: null },
    },
    {
      name: "parses fenced primary",
      raw: { role: "primary", degraded: false, fenced: true },
      expected: { role: "primary", degraded: false, fenced: true, rpo_scope: null },
    },
    {
      name: "normalizes backend authority role to primary",
      raw: { role: "authority", degraded: false, fenced: false },
      expected: { role: "primary", degraded: false, fenced: false, rpo_scope: null },
    },
    {
      name: "parses unset role as valid non-error status",
      raw: { role: "unset", degraded: false, fenced: false },
      expected: { role: "unset", degraded: false, fenced: false, rpo_scope: null },
    },
    {
      name: "parses async replica with synchronous_standby=false",
      raw: {
        role: "replica",
        degraded: false,
        fenced: false,
        rpo_scope: { synchronous_standby: false },
      },
      expected: {
        role: "replica",
        degraded: false,
        fenced: false,
        rpo_scope: { synchronous_standby: false },
      },
    },
    {
      name: "normalizes rpo_scope with null synchronous_standby to null",
      raw: {
        role: "replica",
        degraded: false,
        fenced: false,
        rpo_scope: { synchronous_standby: null },
      },
      expected: { role: "replica", degraded: false, fenced: false, rpo_scope: null },
    },
  ])("$name", ({ raw, expected }) => {
    expect(parseBarbStatusPayload(raw)).toEqual(expected);
  });

  it.each([
    ["null root", null],
    ["array root", []],
    ["missing role", { degraded: false, fenced: false }],
    ["unknown role", { role: "standby", degraded: false, fenced: false }],
    ["string degraded", { role: "primary", degraded: "true", fenced: false }],
    ["numeric fenced", { role: "primary", degraded: false, fenced: 1 }],
    ["null degraded", { role: "primary", degraded: null, fenced: false }],
    ["missing fenced", { role: "primary", degraded: false }],
    [
      "non-object rpo_scope",
      { role: "replica", degraded: false, fenced: false, rpo_scope: "bad" },
    ],
    [
      "non-boolean synchronous_standby",
      { role: "replica", degraded: false, fenced: false, rpo_scope: { synchronous_standby: "false" } },
    ],
    [
      "numeric synchronous_standby",
      { role: "replica", degraded: false, fenced: false, rpo_scope: { synchronous_standby: 0 } },
    ],
  ])("fails closed (returns null) on malformed payload: %s", (_label, raw) => {
    expect(parseBarbStatusPayload(raw)).toBeNull();
  });
});

describe("useBarbStatus (read-only GET, abort lifecycle, fail-safe)", () => {
  const fetchMock = vi.fn<typeof fetch>();

  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    fetchMock.mockReset();
  });

  const okJson = (body: unknown) =>
    fetchMock.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => body,
    } as Response);

  it("issues read-only GET and returns parsed status", async () => {
    okJson({
      role: "replica",
      degraded: false,
      fenced: false,
      rpo_scope: { synchronous_standby: false },
    });
    const { result } = renderHook(() => useBarbStatus({ pollIntervalMs: null }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.error).toBeNull();
    expect(result.current.status).toEqual({
      role: "replica",
      degraded: false,
      fenced: false,
      rpo_scope: { synchronous_standby: false },
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledWith(
      BARB_STATUS_ENDPOINT,
      expect.objectContaining({ method: "GET", signal: expect.any(AbortSignal) }),
    );
    expect(BARB_STATUS_ENDPOINT).toBe("/api/v1/staff/barb/status");
  });

  it("returns fail-safe null status and error on non-2xx HTTP response", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 503,
      json: async () => ({ detail: "unavailable" }),
    } as Response);
    const { result } = renderHook(() => useBarbStatus({ pollIntervalMs: null }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.status).toBeNull();
    expect(result.current.error).toContain("503");
  });

  it("returns fail-safe null status and error on malformed JSON body", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => {
        throw new SyntaxError("Unexpected token");
      },
    } as Response);
    const { result } = renderHook(() => useBarbStatus({ pollIntervalMs: null }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.status).toBeNull();
    expect(result.current.error).toBeTruthy();
  });

  it("returns fail-safe null status and error on network rejection", async () => {
    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const { result } = renderHook(() => useBarbStatus({ pollIntervalMs: null }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.status).toBeNull();
    expect(result.current.error).toBeTruthy();
  });

  it("issues no request when enabled is false", async () => {
    const { result } = renderHook(() =>
      useBarbStatus({ enabled: false, pollIntervalMs: null }),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(fetchMock).not.toHaveBeenCalled();
    expect(result.current.status).toBeNull();
    expect(result.current.error).toBeNull();
  });

  it("aborts in-flight request on unmount without throwing", () => {
    const signals: AbortSignal[] = [];
    fetchMock.mockImplementation((_url, init) => {
      if (init?.signal) signals.push(init.signal);
      return new Promise<Response>(() => {});
    });
    const { unmount } = renderHook(() => useBarbStatus({ pollIntervalMs: null }));
    expect(signals).toHaveLength(1);
    expect(signals[0].aborted).toBe(false);
    unmount();
    expect(signals[0].aborted).toBe(true);
  });

  it("aborts overlapping in-flight poll before issuing the next poll", async () => {
    vi.useFakeTimers();
    const signals: AbortSignal[] = [];
    fetchMock.mockImplementation((_url, init) => {
      if (init?.signal) signals.push(init.signal);
      return new Promise<Response>(() => {});
    });
    renderHook(() => useBarbStatus({ pollIntervalMs: 5_000 }));
    expect(signals).toHaveLength(1);
    expect(signals[0].aborted).toBe(false);
    await act(async () => {
      vi.advanceTimersByTime(5_000);
    });
    expect(signals).toHaveLength(2);
    expect(signals[0].aborted).toBe(true);
    expect(signals[1].aborted).toBe(false);
  });

  it.each([
    0,
    -5,
    500,
    Number.NaN,
    Number.POSITIVE_INFINITY,
    Number.NEGATIVE_INFINITY,
    true as unknown as number,
    false as unknown as number,
    "5000" as unknown as number,
  ])(
    "disables polling for invalid pollIntervalMs %s (no tight timer loop)",
    async (pollIntervalMs) => {
      vi.useFakeTimers();
      fetchMock.mockImplementation(() => new Promise<Response>(() => {}));
      renderHook(() => useBarbStatus({ pollIntervalMs }));
      expect(fetchMock).toHaveBeenCalledTimes(1);
      await act(async () => {
        vi.advanceTimersByTime(120_000);
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
    },
  );
});
