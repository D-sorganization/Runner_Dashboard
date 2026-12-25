/**
 * Fleet Home provider usage payload normalization (#5222 slice 11, backed by #5221).
 * Mirrors backend/staff/provider_usage.py: usedPercent is null iff limitLabel is
 * "Unknown"; observed is null when the ledger was unreadable; resetLabel is never blank.
 */
import type { BadgeTone } from "../../primitives/Badge";

export const UNKNOWN_LABEL = "Unknown";

export interface ProviderObservedUsage {
  runs: number; inputTokens: number; outputTokens: number; wallSeconds: number;
}
export interface ProviderUsageRow {
  provider: string; label: string; billing: string; observed: ProviderObservedUsage | null;
  usedPercent: number | null; limitLabel: string; resetsAt: string | null;
  resetLabel: string; limitSource: string | null;
}
export interface ProviderUsageScope { source: string; machine: string | null; since: string | null; }
export interface ProviderUsageData { scope: ProviderUsageScope | null; providers: ProviderUsageRow[]; }

const isRecord = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const asText = (v: unknown): string | null =>
  typeof v === "string" && v.trim().length > 0 ? v.trim() : null;
const asNonNeg = (v: unknown): number | null =>
  typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;

function normalizeObserved(raw: unknown): ProviderObservedUsage | null {
  if (!isRecord(raw)) return null;
  const runs = asNonNeg(raw.runs);
  if (runs === null) return null;
  return {
    runs: Math.floor(runs),
    inputTokens: Math.floor(asNonNeg(raw.input_tokens) ?? 0),
    outputTokens: Math.floor(asNonNeg(raw.output_tokens) ?? 0),
    wallSeconds: asNonNeg(raw.wall_seconds) ?? 0,
  };
}

function normalizeScope(raw: unknown): ProviderUsageScope | null {
  if (!isRecord(raw)) return null;
  const machine = asText(raw.machine);
  const since = asText(raw.since);
  return !machine && !since ? null : { source: asText(raw.source) ?? "staff-run-ledger", machine, since };
}

function normalizeRow(raw: unknown): ProviderUsageRow | null {
  if (!isRecord(raw)) return null;
  const provider = asText(raw.provider);
  if (!provider) return null;
  const usedPercent = asNonNeg(raw.used_percent);
  const resetsAt = asText(raw.resets_at);
  return {
    provider,
    label: asText(raw.label) ?? provider,
    billing: asText(raw.billing) ?? UNKNOWN_LABEL,
    observed: normalizeObserved(raw.observed),
    usedPercent,
    // Postcondition: usedPercent === null iff limitLabel === "Unknown".
    limitLabel: usedPercent === null ? UNKNOWN_LABEL : (asText(raw.limit_label) ?? UNKNOWN_LABEL),
    resetsAt,
    resetLabel: asText(raw.reset_label) ?? resetsAt ?? UNKNOWN_LABEL,
    limitSource: asText(raw.limit_source),
  };
}

export function normalizeProviderUsagePayload(raw: unknown): ProviderUsageData {
  if (!isRecord(raw)) return { scope: null, providers: [] };
  const providers = Array.isArray(raw.providers)
    ? (raw.providers.map(normalizeRow).filter(Boolean) as ProviderUsageRow[])
    : [];
  return { scope: normalizeScope(raw.observed_scope), providers };
}

export function limitTone(usedPercent: number | null): BadgeTone {
  if (usedPercent === null) return "neutral";
  if (usedPercent >= 90) return "danger";
  return usedPercent >= 75 ? "warning" : "success";
}

export function formatPercent(usedPercent: number): string {
  const rounded = Math.round(usedPercent * 10) / 10;
  return `${Number.isInteger(rounded) ? rounded.toFixed(0) : rounded.toFixed(1)}%`;
}

function formatTokens(total: number): string {
  if (total >= 1_000_000) return `${(total / 1_000_000).toFixed(1)}M tok`;
  return total >= 1_000 ? `${(total / 1_000).toFixed(1)}k tok` : `${total} tok`;
}

function formatDuration(seconds: number): string {
  const whole = Math.max(0, Math.round(seconds));
  if (whole < 60) return `${whole}s`;
  const mins = Math.floor(whole / 60);
  const rem = whole % 60;
  if (mins < 60) return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hrs}h ${remMins}m` : `${hrs}h`;
}

export function formatObservedSummary(observed: ProviderObservedUsage | null): string {
  if (observed === null) return "Observed usage unknown";
  const unit = observed.runs === 1 ? "run" : "runs";
  const tokens = formatTokens(observed.inputTokens + observed.outputTokens);
  return `${observed.runs} ${unit} · ${tokens} · ${formatDuration(observed.wallSeconds)}`;
}

export function formatScopeSummary(scope: ProviderUsageScope | null): string {
  if (!scope) return "Observed staff runs and reported plan limits";
  if (scope.machine && scope.since) return `Observed on ${scope.machine} since ${scope.since}`;
  return scope.since ? `Observed since ${scope.since}` : `Observed on ${scope.machine}`;
}
