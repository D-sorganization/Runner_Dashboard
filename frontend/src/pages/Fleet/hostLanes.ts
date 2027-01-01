/**
 * Fleet Home host-lanes payload normalization (#5217, epic #5222 slice 3).
 *
 * Mirrors the contract of backend/coordination/host_lanes.py: every host row
 * carries a non-empty sample label, and unattributed work (PRs GitHub still
 * lists after the hub's in-memory sessions were lost) is always representable.
 */

export interface HostLanesPr {
  number: number;
  title: string;
  url: string;
  draft: boolean;
  head_ref: string;
}

export interface HostLanesLane {
  session: string;
  agent: string;
  provider: string;
  status: string;
  issue: number | null;
  branch: string;
  repo: string;
  machine: string;
  source: string;
  /** Explicit model/reasoning only (#5675); null means unknown, never guessed. */
  model: string | null;
  reasoning: string | null;
  effort: string | null;
  surface: "host" | "cloud" | null;
  prs: HostLanesPr[];
}

export interface HostLanesRepoRow {
  repo: string;
  lanes: HostLanesLane[];
  prs: HostLanesPr[];
}

export interface HostLanesHostRow {
  host: string;
  online: boolean;
  stale: boolean;
  sampleLabel: string;
  sampledAt?: string;
  repos: HostLanesRepoRow[];
}

export interface HostLanesData {
  hosts: HostLanesHostRow[];
  unattributed: HostLanesRepoRow[];
  prsAvailable: boolean;
  warnings: string[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function asString(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function asFiniteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function normalizePr(raw: unknown): HostLanesPr | null {
  if (!isRecord(raw)) return null;
  const number = asFiniteNumber(raw.number);
  const url = asString(raw.url);
  if (number === null || !url) return null;
  return {
    number,
    title: asString(raw.title),
    url,
    draft: raw.draft === true,
    head_ref: asString(raw.head_ref),
  };
}

function normalizePrs(raw: unknown): HostLanesPr[] {
  return Array.isArray(raw)
    ? (raw.map(normalizePr).filter(Boolean) as HostLanesPr[])
    : [];
}

const MAX_LANE_TEXT = 128;

/** A trimmed short string, else null. Non-strings (bool/number/NaN/container) are rejected. */
function asLaneText(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text && text.length <= MAX_LANE_TEXT ? text : null;
}

function asSurface(value: unknown): "host" | "cloud" | null {
  if (typeof value !== "string") return null;
  const lowered = value.trim().toLowerCase();
  return lowered === "host" || lowered === "cloud" ? lowered : null;
}

function normalizeLane(raw: unknown): HostLanesLane | null {
  if (!isRecord(raw)) return null;
  const session = asString(raw.session);
  if (!session) return null;
  return {
    session,
    agent: asString(raw.agent, "unknown"),
    provider: asString(raw.provider),
    status: asString(raw.status, "unknown"),
    issue: asFiniteNumber(raw.issue),
    branch: asString(raw.branch),
    repo: asString(raw.repo),
    machine: asString(raw.machine),
    source: asString(raw.source),
    model: asLaneText(raw.model),
    reasoning: asLaneText(raw.reasoning),
    effort: asLaneText(raw.effort),
    surface: asSurface(raw.surface),
    prs: normalizePrs(raw.prs),
  };
}

function normalizeRepoRow(raw: unknown): HostLanesRepoRow | null {
  if (!isRecord(raw)) return null;
  // The hub allows a session without a repo; its lanes group under repo "".
  const row = {
    repo: asString(raw.repo),
    lanes: Array.isArray(raw.lanes)
      ? (raw.lanes.map(normalizeLane).filter(Boolean) as HostLanesLane[])
      : [],
    prs: normalizePrs(raw.prs),
  };
  return row.repo || row.lanes.length > 0 || row.prs.length > 0 ? row : null;
}

function normalizeRepoRows(raw: unknown): HostLanesRepoRow[] {
  return Array.isArray(raw)
    ? (raw.map(normalizeRepoRow).filter(Boolean) as HostLanesRepoRow[])
    : [];
}

function hostSampleLabel(host: Record<string, unknown>): string {
  const provided = asString(host.sample_label);
  if (provided) return provided;
  const sampledAt = asString(host._sampled_at);
  // Never a bare dash: an un-sampled host states why (the hub lost its in-memory
  // sessions on restart), a sampled one shows its time.
  return sampledAt ? `Last sampled ${sampledAt}` : "No sample since hub start";
}

function normalizeHostRow(raw: unknown): HostLanesHostRow | null {
  if (!isRecord(raw)) return null;
  const host = asString(raw.host);
  if (!host) return null;
  return {
    host,
    online: raw.online === true,
    stale: raw.stale === true,
    sampleLabel: hostSampleLabel(raw),
    sampledAt: asString(raw._sampled_at) || undefined,
    repos: normalizeRepoRows(raw.repos),
  };
}

function normalizeHostRows(raw: unknown): HostLanesHostRow[] {
  return Array.isArray(raw)
    ? (raw.map(normalizeHostRow).filter(Boolean) as HostLanesHostRow[])
    : [];
}

export function normalizeHostLanesPayload(raw: unknown): HostLanesData {
  const source = isRecord(raw) ? raw : {};
  return {
    hosts: normalizeHostRows(source.hosts),
    unattributed: isRecord(source.unattributed)
      ? normalizeRepoRows(source.unattributed.repos)
      : [],
    prsAvailable: source.prs_available !== false,
    warnings: Array.isArray(source.warnings)
      ? source.warnings.filter((w): w is string => typeof w === "string")
      : [],
  };
}
