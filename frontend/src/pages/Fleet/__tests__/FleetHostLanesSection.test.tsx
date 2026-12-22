// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { FleetHostLanesSection } from "../FleetHostLanesSection";

const PR_LINK = "https://github.com/D-sorganization/Runner_Dashboard/pull/5227";

function hostRow(overrides: Record<string, unknown> = {}) {
  return {
    host: "deskcomputer",
    online: true,
    stale: false,
    _sampled_at: "2026-12-22T09:55:04Z",
    sample_label: "Last sampled 2026-12-22T09:55:04Z",
    repos: [
      {
        repo: "Runner_Dashboard",
        lanes: [
          {
            session: "claude-rd-1",
            agent: "claude",
            provider: "anthropic",
            machine: "deskcomputer",
            source: "hub",
            status: "running",
            issue: 5217,
            branch: "hitman/ud-5217",
            target: "Closes #5217",
            repo: "Runner_Dashboard",
            prs: [
              {
                number: 5227,
                title: "feat(fleet-home): serve host rows",
                url: PR_LINK,
                draft: false,
                head_ref: "hitman/ud-5217",
              },
            ],
          },
        ],
        prs: [],
      },
    ],
    ...overrides,
  };
}

function payload(overrides: Record<string, unknown> = {}) {
  return {
    hosts: [hostRow()],
    unattributed: {
      repos: [
        {
          repo: "Repository_Management",
          lanes: [],
          prs: [
            {
              number: 44,
              title: "chore: sync fleet rules",
              url: "https://github.com/D-sorganization/Repository_Management/pull/44",
              draft: true,
              head_ref: "chore/sync",
            },
          ],
        },
      ],
    },
    prs_available: true,
    warnings: [],
    generated_at: "2026-12-22T10:00:00Z",
    ...overrides,
  };
}

describe("FleetHostLanesSection (#5217)", () => {
  it("lists each online host's lanes with repo and linked PR", () => {
    render(<FleetHostLanesSection payload={payload()} />);

    const region = screen.getByRole("region", { name: "Fleet Host Lanes" });
    expect(region).toBeInTheDocument();
    expect(screen.getByText("deskcomputer")).toBeInTheDocument();
    expect(screen.getByText("Runner_Dashboard")).toBeInTheDocument();
    expect(screen.getByText(/claude-rd-1/)).toBeInTheDocument();
    const prLink = screen.getByRole("link", { name: /#5227/ });
    expect(prLink).toHaveAttribute("href", PR_LINK);
  });

  it("shows a stale host's last sample time, never a dash", () => {
    render(
      <FleetHostLanesSection
        payload={payload({
          hosts: [
            hostRow({
              host: "buildvm",
              online: false,
              stale: true,
              _sampled_at: "2026-12-22T07:10:00Z",
              sample_label: "Last sampled 2026-12-22T07:10:00Z",
              repos: [],
            }),
          ],
        })}
      />,
    );

    expect(screen.getByText("buildvm")).toBeInTheDocument();
    expect(
      screen.getByText("Last sampled 2026-12-22T07:10:00Z"),
    ).toBeInTheDocument();
    expect(screen.getByText("buildvm").parentElement?.textContent).not.toMatch(
      /—|–|\s-\s/,
    );
  });

  it("shows an explicit no-sample label when the hub never sampled the host", () => {
    render(
      <FleetHostLanesSection
        payload={payload({
          hosts: [
            hostRow({
              _sampled_at: null,
              sample_label: "No sample since hub start",
              repos: [],
            }),
          ],
        })}
      />,
    );

    expect(screen.getByText("No sample since hub start")).toBeInTheDocument();
  });

  it("derives the sample label from _sampled_at when the field is missing", () => {
    render(
      <FleetHostLanesSection
        payload={payload({
          hosts: [hostRow({ sample_label: undefined })],
        })}
      />,
    );

    expect(
      screen.getByText(/Last sampled 2026-12-22T09:55:04Z/),
    ).toBeInTheDocument();
  });

  it("keeps the Unattributed row with its orphan PRs when no lane links to a host", () => {
    // Hub restart: sessions were in-memory and are gone; GitHub PRs remain.
    render(
      <FleetHostLanesSection
        payload={payload({
          hosts: [hostRow({ repos: [] })],
        })}
      />,
    );

    expect(screen.getByText("Unattributed")).toBeInTheDocument();
    const prLink = screen.getByRole("link", { name: /#44/ });
    expect(prLink).toHaveAttribute(
      "href",
      "https://github.com/D-sorganization/Repository_Management/pull/44",
    );
  });

  it("renders the Unattributed row even when there is nothing unattributed", () => {
    render(
      <FleetHostLanesSection
        payload={payload({ unattributed: { repos: [] } })}
      />,
    );

    expect(screen.getByText("Unattributed")).toBeInTheDocument();
    expect(screen.getByText(/No unattributed work/)).toBeInTheDocument();
  });

  it("says PR links are unknown when prs_available is false", () => {
    render(
      <FleetHostLanesSection payload={payload({ prs_available: false })} />,
    );

    expect(screen.getByText(/PR links unavailable/)).toBeInTheDocument();
  });

  it("surfaces backend warnings naming a degraded source", () => {
    render(
      <FleetHostLanesSection
        payload={payload({ warnings: ["open PRs unavailable: still loading"] })}
      />,
    );

    expect(
      screen.getByText(/open PRs unavailable: still loading/),
    ).toBeInTheDocument();
  });

  it("holds a pending state without dash placeholders while loading", () => {
    render(<FleetHostLanesSection payload={{}} loading />);

    expect(screen.getByText(/Loading host lanes…/)).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: /#5227/ }),
    ).not.toBeInTheDocument();
  });

  it("keeps lanes that registered without a repo, on a host and Unattributed", () => {
    const repoless = (session: string) => ({
      repo: "",
      lanes: [{ session, agent: "claude", status: "running", repo: "" }],
      prs: [],
    });
    render(
      <FleetHostLanesSection
        payload={payload({
          hosts: [hostRow({ repos: [repoless("on-host")] })],
          unattributed: { repos: [repoless("no-host")] },
        })}
      />,
    );

    expect(screen.getByText(/on-host/)).toBeInTheDocument();
    expect(screen.getByText(/no-host/)).toBeInTheDocument();
    expect(screen.getAllByText("No repo")).toHaveLength(2);
    expect(screen.queryByText(/No active lanes/)).not.toBeInTheDocument();
    expect(screen.queryByText(/No unattributed work/)).not.toBeInTheDocument();
  });

  it("reports its own failure with a retry and keeps the Unattributed row", () => {
    const onRetry = vi.fn();
    render(
      <FleetHostLanesSection
        payload={{}}
        error="/api/coordination/host-lanes: offline"
        onRetry={onRetry}
      />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(
      "/api/coordination/host-lanes: offline",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Unattributed")).toBeInTheDocument();
  });

  it("fails closed on a malformed payload but still renders the Unattributed row", () => {
    render(<FleetHostLanesSection payload={undefined} />);

    expect(
      screen.getByRole("region", { name: "Fleet Host Lanes" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Unattributed")).toBeInTheDocument();
  });
});
