/**
 * useBarbStatus.ts — read-only polling of the Barb authority status
 * (#5172, slice 2709; RM#2818 / ADR 0008).
 *
 * Contract: this module only ever issues GET /api/v1/staff/barb/status.
 * It never promotes, fences, or fails over — there is no auto-promotion
 * UI. Malformed payloads fail closed to `status: null` with an error
 * string; parseBarbStatusPayload never throws.
 */
import { useEffect, useState } from "react";
import type { paths } from "../../lib/api-types";

export const BARB_STATUS_ENDPOINT = "/api/v1/staff/barb/status" as const;
export const DEFAULT_BARB_POLL_INTERVAL_MS = 30_000;
export const MIN_BARB_POLL_INTERVAL_MS = 1_000;

export type BarbRole = "primary" | "replica" | "unset";

export interface BarbRpoScope {
  readonly synchronous_standby: boolean;
}

export interface BarbStatusData {
  readonly role: BarbRole;
  readonly degraded: boolean;
  readonly fenced: boolean;
  readonly rpo_scope: BarbRpoScope | null;
}

export interface UseBarbStatusOptions {
  readonly pollIntervalMs?: number | null;
  readonly enabled?: boolean;
}

export interface BarbStatusHookResult {
  readonly status: BarbStatusData | null;
  readonly loading: boolean;
  readonly error: string | null;
}

// Compile-time schema-parity guard (AC-05): referencing the generated
// 200-response type for this endpoint means removing or breaking that
// path in api-types.ts fails `tsc --noEmit`. The backend currently
// returns an untyped dict, so the guard asserts the JSON body stays a
// string-keyed record and narrows automatically when the OpenAPI
// schema gains the concrete Barb status fields.
type ApiBarbStatus200 =
  paths["/api/v1/staff/barb/status"]["get"]["responses"][200]["content"]["application/json"];
type AssertExtends<Actual, Expected extends Actual> = [Expected] extends [Actual]
  ? true
  : never;
export type BarbStatusSchemaParityCheck = AssertExtends<
  ApiBarbStatus200,
  Record<string, unknown>
>;

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseRpoScope(raw: unknown): BarbRpoScope | null | undefined {
  if (raw === undefined || raw === null) return null;
  if (!isPlainRecord(raw)) return undefined;
  const standby = raw["synchronous_standby"];
  if (standby === undefined || standby === null) return null;
  if (typeof standby !== "boolean") return undefined;
  return Object.freeze({ synchronous_standby: standby });
}

/**
 * Parse an undecoded Barb status payload. Accepts any JSON-decoded
 * value without throwing. Returns a frozen BarbStatusData iff role
 * ("primary", "authority" normalized to "primary", "replica", or
 * "unset"), degraded, and fenced have exact types and rpo_scope is
 * absent/null or carries a boolean synchronous_standby; otherwise
 * returns null (fail closed).
 */
export function parseBarbStatusPayload(raw: unknown): BarbStatusData | null {
  if (!isPlainRecord(raw)) return null;

  const roleRaw = raw["role"];
  let role: BarbRole;
  if (roleRaw === "primary" || roleRaw === "authority") {
    role = "primary";
  } else if (roleRaw === "replica") {
    role = "replica";
  } else if (roleRaw === "unset") {
    role = "unset";
  } else {
    return null;
  }

  const degraded = raw["degraded"];
  const fenced = raw["fenced"];
  if (typeof degraded !== "boolean" || typeof fenced !== "boolean") {
    return null;
  }

  const rpoScope = parseRpoScope(raw["rpo_scope"]);
  if (rpoScope === undefined) return null;

  return Object.freeze({ role, degraded, fenced, rpo_scope: rpoScope });
}

function validPollIntervalMs(pollIntervalMs: number | null | undefined): number | null {
  if (pollIntervalMs === undefined) return DEFAULT_BARB_POLL_INTERVAL_MS;
  if (pollIntervalMs === null) return null;
  if (!Number.isFinite(pollIntervalMs) || pollIntervalMs < MIN_BARB_POLL_INTERVAL_MS) {
    return null;
  }
  return pollIntervalMs;
}

function errorMessageOf(err: unknown): string {
  if (err instanceof Error && err.message) return err.message;
  return "Barb status request failed";
}

export function useBarbStatus(
  options: UseBarbStatusOptions = {},
): BarbStatusHookResult {
  const { pollIntervalMs, enabled } = options;
  const isEnabled = enabled !== false;
  const [result, setResult] = useState<BarbStatusHookResult>({
    status: null,
    loading: isEnabled,
    error: null,
  });

  useEffect(() => {
    if (!isEnabled) {
      setResult({ status: null, loading: false, error: null });
      return;
    }

    let cancelled = false;
    let controller: AbortController | null = null;

    const tick = () => {
      controller?.abort();
      const current = new AbortController();
      controller = current;
      setResult((prev) => ({ ...prev, loading: true }));

      void (async () => {
        try {
          const response = await fetch(BARB_STATUS_ENDPOINT, {
            method: "GET",
            signal: current.signal,
          });
          if (!response.ok) {
            throw new Error(
              `Barb status request failed (${response.status})`,
            );
          }
          const body: unknown = await response.json();
          const parsed = parseBarbStatusPayload(body);
          if (cancelled || current.signal.aborted) return;
          if (parsed === null) {
            setResult({
              status: null,
              loading: false,
              error: "Malformed Barb status payload",
            });
            return;
          }
          setResult({ status: parsed, loading: false, error: null });
        } catch (err) {
          if (cancelled || current.signal.aborted) return;
          if (err instanceof Error && err.name === "AbortError") return;
          setResult({
            status: null,
            loading: false,
            error: errorMessageOf(err),
          });
        }
      })();
    };

    tick();
    const intervalMs = validPollIntervalMs(pollIntervalMs);
    const timer =
      intervalMs === null ? null : window.setInterval(tick, intervalMs);

    return () => {
      cancelled = true;
      if (timer !== null) window.clearInterval(timer);
      controller?.abort();
    };
  }, [isEnabled, pollIntervalMs]);

  return result;
}
