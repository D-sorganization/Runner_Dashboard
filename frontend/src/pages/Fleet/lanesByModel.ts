/**
 * Lanes-by-model grouping (#5675, epic #5674).
 *
 * One combined view over the host-lanes payload: lanes grouped by provider,
 * each row showing host/cloud placement, model and reasoning. Values a lane
 * does not explicitly carry are shown as \"Unknown\" and never guessed from
 * the agent name (a \"claude\" agent does not imply a model).
 */

import {
  normalizeHostLanesPayload,
  type HostLanesData,
  type HostLanesLane,
} from "./hostLanes";

export const UNKNOWN_LABEL = "Unknown";

export const PROVIDER_ORDER = [
  "Claude",
  "Gemini",
  "Codex",
  "Muse",
  "Grok",
  "Other",
  "Unknown",
] as const;

export type ProviderGroup = (typeof PROVIDER_ORDER)[number];

export interface LaneByModelRow {
  session: string;
  repo: string;
  agent: string;
  status: string;
  providerGroup: ProviderGroup;
  hostLabel: string;
  surfaceLabel: string;
  modelLabel: string;
  reasoningLabel: string;
}

export interface LaneByModelGroup {
  provider: ProviderGroup;
  lanes: LaneByModelRow[];
}

export interface LanesByModelData {
  groups: LaneByModelGroup[];
  total: number;
  warnings: string[];
}

const PROVIDER_TOKENS: ReadonlyArray<readonly [ProviderGroup, readonly string[]]> = [
  ["Claude", ["claude", "anthropic"]],
  ["Gemini", ["gemini", "google"]],
  ["Codex", ["codex", "openai"]],
  ["Muse", ["muse"]],
  ["Grok", ["grok", "xai"]],
];

function cleanText(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text && text.length <= 128 ? text : null;
}

/** Canonical provider group from an explicit provider (falling back to the agent token). */
export function providerGroupFor(lane: Pick<HostLanesLane, "provider" | "agent">): ProviderGroup {
  for (const candidate of [lane.provider, lane.agent]) {
    const text = cleanText(candidate)?.toLowerCase();
    if (!text) continue;
    for (const [group, tokens] of PROVIDER_TOKENS) {
      if (tokens.some((token) => text.includes(token))) return group;
    }
    return "Other";
  }
  return "Unknown";
}

function toRow(
  lane: HostLanesLane,
  hostLabel: string | null,
  hostKnown: boolean,
): LaneByModelRow {
  const surface = lane.surface ?? (hostKnown ? "host" : null);
  return {
    session: lane.session,
    repo: lane.repo,
    agent: lane.agent,
    status: lane.status,
    providerGroup: providerGroupFor(lane),
    hostLabel: cleanText(hostLabel) ?? cleanText(lane.machine) ?? UNKNOWN_LABEL,
    surfaceLabel: surface ?? UNKNOWN_LABEL,
    modelLabel: cleanText(lane.model) ?? UNKNOWN_LABEL,
    reasoningLabel: cleanText(lane.reasoning) ?? cleanText(lane.effort) ?? UNKNOWN_LABEL,
  };
}

/** Group every lane in a host-lanes payload (hosts first, then unattributed) by provider. */
export function buildLanesByModel(payload: unknown): LanesByModelData {
  const data: HostLanesData = normalizeHostLanesPayload(payload);
  const rows: LaneByModelRow[] = [];
  for (const host of data.hosts) {
    for (const repo of host.repos) {
      for (const lane of repo.lanes) rows.push(toRow(lane, host.host, true));
    }
  }
  for (const repo of data.unattributed) {
    for (const lane of repo.lanes) rows.push(toRow(lane, null, false));
  }
  const byGroup = new Map<ProviderGroup, LaneByModelRow[]>();
  for (const row of rows) {
    const list = byGroup.get(row.providerGroup) ?? [];
    list.push(row);
    byGroup.set(row.providerGroup, list);
  }
  const groups = PROVIDER_ORDER.filter((provider) => byGroup.has(provider)).map((provider) => ({
    provider,
    lanes: [...(byGroup.get(provider) ?? [])].sort(
      (a, b) =>
        a.modelLabel.localeCompare(b.modelLabel) || a.session.localeCompare(b.session),
    ),
  }));
  return { groups, total: rows.length, warnings: data.warnings };
}
