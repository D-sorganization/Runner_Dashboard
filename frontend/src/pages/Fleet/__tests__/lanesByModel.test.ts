import { describe, expect, it } from "vitest";
import { buildLanesByModel, UNKNOWN_LABEL } from "../lanesByModel";

function payload(lanes: unknown[], unattributedLanes: unknown[] = []) {
  return {
    hosts: [
      {
        host: "Desk",
        online: true,
        stale: false,
        sample_label: "Last sampled 2026-12-22T09:55:04Z",
        repos: [{ repo: "Tools", lanes, prs: [] }],
      },
    ],
    unattributed: {
      repos: [{ repo: "Tools", lanes: unattributedLanes, prs: [] }],
    },
    prs_available: true,
    warnings: [],
  };
}

const base = {
  session: "s1",
  agent: "codex",
  provider: "openai",
  status: "running",
  issue: null,
  branch: "",
  repo: "Tools",
  prs: [],
  machine: "Desk",
  source: "hub",
};

describe("buildLanesByModel (#5675)", () => {
  it("groups by canonical provider with host, model and reasoning", () => {
    const { groups, total } = buildLanesByModel(
      payload([
        { ...base, session: "c1", agent: "claude", provider: "anthropic", model: "claude-sonnet", reasoning: "high" },
        { ...base, session: "c2", agent: "codex", provider: "openai", model: "gpt-6.1-sol", effort: "medium" },
        { ...base, session: "g1", agent: "gemini", provider: "google", model: "gemini-x", reasoning: "low" },
      ]),
    );
    expect(total).toBe(3);
    expect(groups.map((g) => g.provider)).toEqual(["Claude", "Gemini", "Codex"]);
    expect(groups[0].lanes[0]).toMatchObject({
      session: "c1",
      hostLabel: "Desk",
      surfaceLabel: "host",
      modelLabel: "claude-sonnet",
      reasoningLabel: "high",
    });
    expect(groups[2].lanes[0].reasoningLabel).toBe("medium");
  });

  it("shows unknown for missing or invalid values, never guesses a model", () => {
    const { groups } = buildLanesByModel(
      payload([
        { ...base, session: "u1", agent: "", provider: "", model: 42, reasoning: true },
        { ...base, session: "u2", agent: "cursor", provider: "cursor", model: null },
      ]),
    );
    const rows = groups.flatMap((g) => g.lanes);
    expect(rows.map((r) => r.modelLabel)).toEqual([UNKNOWN_LABEL, UNKNOWN_LABEL]);
    expect(rows.map((r) => r.reasoningLabel)).toEqual([UNKNOWN_LABEL, UNKNOWN_LABEL]);
    expect(groups.map((g) => g.provider)).toEqual(["Other", "Unknown"]);
  });

  it("uses explicit cloud surface and unknown host for unattributed lanes", () => {
    const { groups, total } = buildLanesByModel(
      payload([], [
        { ...base, session: "cl1", agent: "muse", provider: "muse", surface: "cloud", machine: "", model: "muse-ember-1.1" },
        { ...base, session: "cl2", agent: "grok", provider: "xai", machine: "nowhere" },
      ]),
    );
    expect(total).toBe(2);
    const rows = groups.flatMap((g) => g.lanes);
    const bySession = Object.fromEntries(rows.map((r) => [r.session, r]));
    expect(bySession.cl1).toMatchObject({ hostLabel: UNKNOWN_LABEL, surfaceLabel: "cloud", providerGroup: "Muse" });
    expect(bySession.cl2.surfaceLabel).toBe(UNKNOWN_LABEL);
    expect(bySession.cl2.hostLabel).toBe("nowhere");
  });

  it("returns no groups for malformed payloads", () => {
    expect(buildLanesByModel(undefined)).toEqual({ groups: [], total: 0, warnings: [] });
    expect(buildLanesByModel({ hosts: "nope" })).toEqual({ groups: [], total: 0, warnings: [] });
    expect(buildLanesByModel(null)).toEqual({ groups: [], total: 0, warnings: [] });
  });
});
