// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { FleetProviderUsageSection } from "../FleetProviderUsageSection";

const makeProvider = (provider: string, label: string, overrides: Record<string, unknown> = {}) => ({
  provider, label, billing: "subscription",
  observed: { runs: 0, input_tokens: 0, output_tokens: 0, wall_seconds: 0 },
  used_percent: null, limit_label: "Unknown", resets_at: null, reset_label: "Unknown", limit_source: null,
  ...overrides,
});

const SEVEN_PROVIDERS = [
  makeProvider("claude", "Claude Code", {
    observed: { runs: 12, input_tokens: 45_200, output_tokens: 12_800, wall_seconds: 365 },
    used_percent: 42.5, limit_label: "100% of 5-hour window",
    resets_at: "2026-12-25T15:00:00Z", reset_label: "2026-12-25T15:00:00Z", limit_source: "claude-plan",
  }),
  makeProvider("codex", "Codex", {
    observed: { runs: 5, input_tokens: 18_000, output_tokens: 4_100, wall_seconds: 120 },
    used_percent: 82, limit_label: "100% of weekly window",
    resets_at: "2026-12-28T00:00:00Z", reset_label: "2026-12-28T00:00:00Z", limit_source: "codex-plan",
  }),
  makeProvider("antigravity", "Antigravity / Gemini", {
    observed: { runs: 3, input_tokens: 9_500, output_tokens: 2_000, wall_seconds: 75 },
    used_percent: 95, limit_label: "100% of plan quota",
    resets_at: "2026-12-25T18:00:00Z", reset_label: "2026-12-25T18:00:00Z", limit_source: "usage-tracker",
  }),
  makeProvider("cursor-agent", "Cursor"),
  makeProvider("grok", "Grok", {
    observed: { runs: 1, input_tokens: 500, output_tokens: 200, wall_seconds: 12 },
    resets_at: "2026-12-26T00:00:00Z", reset_label: "2026-12-26T00:00:00Z", limit_source: "usage-tracker",
  }),
  makeProvider("qwen", "Qwen Code", { observed: null }),
  makeProvider("muse", "Muse Code"),
];

const payload = (overrides: Record<string, unknown> = {}) => ({
  observed_scope: { source: "staff-run-ledger", machine: "hub-a", since: "2026-12-25T00:00:00Z" },
  providers: SEVEN_PROVIDERS,
  ...overrides,
});

describe("FleetProviderUsageSection (#5222 slice 11)", () => {
  it("renders all 7 provider usage rows with observed usage and known limits", () => {
    render(<FleetProviderUsageSection payload={payload()} />);
    expect(screen.getByRole("region", { name: "Provider Usage" })).toBeInTheDocument();
    expect(screen.getByText("Provider Usage (7)")).toBeInTheDocument();
    expect(screen.getByText(/hub-a/)).toBeInTheDocument();
    for (const entry of SEVEN_PROVIDERS) {
      expect(within(screen.getByTestId(`provider-usage-row-${entry.provider}`)).getByText(entry.label)).toBeInTheDocument();
    }
    const claude = screen.getByTestId("provider-usage-row-claude");
    expect(within(claude).getByText("42.5%")).toBeInTheDocument();
    expect(within(claude).getByText(/100% of 5-hour window/)).toBeInTheDocument();
    expect(within(claude).getByText(/12 runs/)).toBeInTheDocument();
    expect(within(claude).getByRole("progressbar", { name: /Claude Code usage/i })).toHaveAttribute("aria-valuenow", "42.5");
  });

  it("labels unknown limits and resets without fabricating zero percentages or dashes", () => {
    render(<FleetProviderUsageSection payload={payload()} />);
    const cursor = screen.getByTestId("provider-usage-row-cursor-agent");
    expect(within(cursor).getByText(/Limit: Unknown/)).toBeInTheDocument();
    expect(within(cursor).getByText(/Reset: Unknown/)).toBeInTheDocument();
    expect(within(cursor).queryByRole("progressbar")).not.toBeInTheDocument();
    expect(cursor.textContent).not.toMatch(/0%|—|–|\s-\s/);
  });

  it("preserves a known reset label even when the plan limit is unknown", () => {
    render(<FleetProviderUsageSection payload={payload()} />);
    const grok = screen.getByTestId("provider-usage-row-grok");
    expect(within(grok).getByText(/Limit: Unknown/)).toBeInTheDocument();
    expect(within(grok).getByText(/Reset: 2026-12-26T00:00:00Z/)).toBeInTheDocument();
    expect(within(grok).queryByRole("progressbar")).not.toBeInTheDocument();
  });

  it("enforces the contract invariant when limit_label is set without a finite used_percent", () => {
    render(
      <FleetProviderUsageSection
        payload={payload({
          providers: [makeProvider("codex", "Codex", { used_percent: null, limit_label: "100% of fabricated", reset_label: "" })],
        })}
      />,
    );
    const row = screen.getByTestId("provider-usage-row-codex");
    expect(within(row).getByText(/Limit: Unknown/)).toBeInTheDocument();
    expect(within(row).getByText(/Reset: Unknown/)).toBeInTheDocument();
    expect(within(row).queryByText(/fabricated/)).not.toBeInTheDocument();
  });

  it("reports unknown observed usage when the ledger is unreadable", () => {
    render(<FleetProviderUsageSection payload={payload()} />);
    const qwen = screen.getByTestId("provider-usage-row-qwen");
    expect(within(qwen).getByText(/Observed usage unknown/i)).toBeInTheDocument();
    expect(within(qwen).queryByText(/0 runs/)).not.toBeInTheDocument();
  });

  it("holds a pending state without dash placeholders while loading", () => {
    render(<FleetProviderUsageSection payload={{}} loading />);
    expect(screen.getByText(/Loading provider usage…/)).toBeInTheDocument();
    expect(screen.queryByTestId("provider-usage-row-claude")).not.toBeInTheDocument();
  });

  it("reports its own failure with a retry button", () => {
    const onRetry = vi.fn();
    render(<FleetProviderUsageSection payload={{}} error="/api/usage: HTTP 503" onRetry={onRetry} />);
    expect(screen.getByRole("alert")).toHaveTextContent("/api/usage: HTTP 503");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("fails closed gracefully on an empty or malformed payload", () => {
    render(<FleetProviderUsageSection payload={undefined} />);
    const region = screen.getByRole("region", { name: "Provider Usage" });
    expect(region).toBeInTheDocument();
    expect(screen.getByText(/No provider usage data reported/i)).toBeInTheDocument();
    expect(region.textContent).not.toMatch(/—|–/);
  });
});
