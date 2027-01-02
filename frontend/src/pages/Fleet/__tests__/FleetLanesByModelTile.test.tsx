// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { FleetLanesByModelTile } from "../FleetLanesByModelTile";

function payload() {
  return {
    hosts: [
      {
        host: "Desk",
        online: true,
        stale: false,
        sample_label: "Last sampled 2026-12-22T09:55:04Z",
        repos: [
          {
            repo: "Tools",
            lanes: [
              {
                session: "c1",
                agent: "claude",
                provider: "anthropic",
                status: "running",
                issue: null,
                branch: "",
                repo: "Tools",
                prs: [],
                machine: "Desk",
                source: "hub",
                model: "claude-sonnet",
                reasoning: "high",
              },
              {
                session: "u1",
                agent: "mystery",
                provider: "",
                status: "running",
                issue: null,
                branch: "",
                repo: "Tools",
                prs: [],
                machine: "Desk",
                source: "hub",
              },
            ],
            prs: [],
          },
        ],
      },
    ],
    unattributed: { repos: [] },
    prs_available: true,
    warnings: [],
  };
}

describe("FleetLanesByModelTile (#5675)", () => {
  it("renders one combined card grouped by provider", () => {
    render(<FleetLanesByModelTile payload={payload()} />);
    const region = screen.getByRole("region", { name: "Lanes by model" });
    expect(region).toBeInTheDocument();
    expect(screen.getByText(/Lanes by model \(2\)/)).toBeInTheDocument();
    expect(screen.getByText("Claude")).toBeInTheDocument();
    expect(screen.getByText(/claude-sonnet/)).toBeInTheDocument();
    expect(screen.getAllByText("Unknown").length).toBeGreaterThanOrEqual(2);
  });

  it("does not present an unavailable source as no lanes running", () => {
    render(
      <FleetLanesByModelTile
        payload={{ hosts: [], unattributed: { repos: [] }, warnings: ["coordination sessions unavailable: down"] }}
        error="down"
      />,
    );
    expect(screen.getByText(/coordination sessions unavailable/)).toBeInTheDocument();
    expect(screen.queryByText(/^No running lanes$/)).not.toBeInTheDocument();
  });

  it("renders the same session in two repos as two rows", () => {
    const p = payload();
    (p.hosts[0].repos[0].lanes[0] as { repo: string }).repo = "Tools";
    p.hosts[0].repos.push({
      repo: "Other",
      lanes: [{ ...p.hosts[0].repos[0].lanes[0], repo: "Other" }],
      prs: [],
    });
    render(<FleetLanesByModelTile payload={p} />);
    expect(screen.getAllByText("c1")).toHaveLength(2);
  });

  it("shows an empty state instead of blank unknowns when there are no lanes", () => {
    render(<FleetLanesByModelTile payload={{ hosts: [], unattributed: { repos: [] } }} />);
    expect(screen.getByText(/No running lanes/)).toBeInTheDocument();
  });
});
