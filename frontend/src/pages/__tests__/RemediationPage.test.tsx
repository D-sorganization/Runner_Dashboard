// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RemediationPage } from "../RemediationPage";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

beforeEach(() => {
  localStorage.clear();
});

function jsonResponse(body: unknown, init?: ResponseInit): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
    ...init,
  });
}

const FAILED_RUN = {
  id: 4242,
  conclusion: "failure",
  name: "CI Standard",
  repository: { name: "alpha" },
  head_branch: "fix/thing",
  created_at: "2026-06-01T12:34:56Z",
  html_url: "https://github.com/D-sorganization/alpha/actions/runs/4242",
};

function registryPayload(): unknown {
  return {
    schema_version: "1.0.0",
    providers: [
      {
        id: "codex-cli",
        dashboard_id: "codex_cli",
        label: "Codex CLI",
        auth_mode: "github_app",
        resource: "runner",
        enabled: true,
      },
      {
        id: "jules-api",
        dashboard_id: "jules_api",
        label: "Jules API",
        auth_mode: "api_key",
        resource: "runner",
        enabled: false,
      },
    ],
    auth_kinds: [],
    task_classes: [],
    capabilities: [],
  };
}

function endpointPayload(url: string): unknown {
  switch (url) {
    case "/api/agent-remediation/config":
      return {
        policy: {
          default_provider: "jules_api",
          max_same_failure_attempts: 4,
          workflow_type_rules: {},
        },
        providers: {
          jules_api: { label: "Jules API", notes: "cloud" },
          codex_cli: { label: "Codex CLI", notes: "local" },
        },
        availability: {
          jules_api: { available: true, status: "ready" },
        },
      };
    case "/api/agent-remediation/workflows":
      return { workflows: [] };
    case "/api/agent-remediation/history":
      return { history: [] };
    case "/api/runs/enriched?per_page=50":
      return { runs: [FAILED_RUN] };
    case "/api/runs?per_page=30":
      return { runs: [] };
    default:
      throw new Error("unexpected GET " + url);
  }
}

async function flushAsync(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 0);
    });
  });
}

// The provider-registry response commits asynchronously; when it lands,
// `refresh` is regenerated (registry is a useCallback dep), the mount effect
// re-runs a second load cycle, and that cycle's invalidatePlan() silently
// drops any preview requested before it (the previewVersion guard). Under
// CI load the registry commit used to flush after a test's Preview click —
// the #5306 merge-queue flake on "Unable to find an element with the text:
// fix alpha". Wait for both load cycles and drain the queue before clicking.
async function settleRemediationLoads(
  fetchMock: ReturnType<typeof mockRemediationFetch>,
): Promise<void> {
  await waitFor(() =>
    expect(
      fetchMock.mock.calls.filter(([input]) =>
        String(input).startsWith("/api/runs/enriched"),
      ).length,
    ).toBeGreaterThanOrEqual(2),
  );
  await flushAsync();
}

function mockRemediationFetch(source?: "enriched" | "raw" | "empty" | "array" | "unavailable" | Promise<void>) {
  return vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    if (url.includes("/api/providers/registry")) {
      return Promise.resolve(jsonResponse(registryPayload()));
    }
    if (url === "/api/agent-remediation/config" && init?.method === "PUT") {
      expect(JSON.parse(String(init.body))).toMatchObject({
        policy: { max_same_failure_attempts: 7 },
      });
      return Promise.resolve(
        jsonResponse({
          policy: { default_provider: "jules_api", max_same_failure_attempts: 7 },
          providers: {},
          availability: {},
        }),
      );
    }
    if (url === "/api/agent-remediation/plan") {
      expect(init?.method).toBe("POST");
      expect(JSON.parse(String(init.body))).toMatchObject({
        repository: "alpha",
        workflow_name: "CI Standard",
        branch: "fix/thing",
        run_id: 4242,
        provider_override: "codex_cli",
      });
      return Promise.resolve(
        jsonResponse({
          decision: {
            accepted: true,
            provider_id: "codex_cli",
            prompt_preview: "fix alpha",
          },
        }),
      );
    }
    if (url === "/api/agent-remediation/dispatch") {
      expect(init?.method).toBe("POST");
      expect(JSON.parse(String(init.body))).toMatchObject({
        repository: "alpha",
        run_id: 4242,
        provider: "codex_cli",
      });
      return Promise.resolve(
        jsonResponse({ provider: "codex_cli", workflow: "remediation.yml" }),
      );
    }
    if (source && url.startsWith("/api/runs")) {
      if (source instanceof Promise) return source.then(() => jsonResponse(endpointPayload(url)));
      if (source === "unavailable") return Promise.resolve(jsonResponse({}, { status: 403 }));
      if (source === "empty") return Promise.resolve(jsonResponse({ workflow_runs: [] }));
      if (source === "array") return Promise.resolve(jsonResponse([FAILED_RUN]));
      const include = url.includes("/enriched") === (source === "enriched");
      return Promise.resolve(jsonResponse({ workflow_runs: include ? [FAILED_RUN] : [] }));
    }
    return Promise.resolve(jsonResponse(endpointPayload(url)));
  });
}

describe("RemediationPage", () => {
  it.each(["enriched", "raw", "array"] as const)("reads workflow runs from the %s response", async source => {
    mockRemediationFetch(source);
    render(<RemediationPage />);
    expect(await screen.findByText(/alpha · CI Standard · fix\/thing #4242/)).toBeVisible();
  });

  it("loads remediation controls and failed runs for the native route", async () => {
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    const fetchMock = mockRemediationFetch(pending);
    render(<RemediationPage />);

    expect(await screen.findByText("Manual Dispatch")).toBeInTheDocument();
    expect(screen.getByText("Loading workflow runs…")).toBeVisible();
    expect(screen.queryByText(/No failed runs/)).toBeNull();
    await act(async () => { finish(); });
    expect(
      await screen.findByText(/alpha · CI Standard · fix\/thing #4242/),
    ).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/agent-remediation/config",
      expect.objectContaining({ headers: expect.any(Headers) }),
    );
  });

  it("invalidates an accepted plan after refreshing the underlying sample", async () => {
    const fetchMock = mockRemediationFetch();
    render(<RemediationPage />);
    await screen.findByText("Preview");
    await settleRemediationLoads(fetchMock);
    fireEvent.click(screen.getByText("Preview"));
    expect(await screen.findByText("fix alpha")).toBeVisible();
    expect(screen.getByTestId("fix-failed-run")).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByText("Preview").closest("button")).toBeEnabled());
    expect(screen.getByTestId("fix-failed-run")).toBeDisabled();
  });

  it("keeps an empty workflow_runs list empty", async () => {
    mockRemediationFetch("empty");
    render(<RemediationPage />);
    expect(await screen.findByText(/No failed runs in the current dashboard sample/)).toBeVisible();
    expect(screen.queryByTestId("fix-failed-run")).toBeNull();
  });

  it("does not report an empty sample when both workflow endpoints fail", async () => {
    mockRemediationFetch("unavailable");
    render(<RemediationPage />);
    expect(await screen.findByText("Workflow runs unavailable.")).toBeVisible();
    expect(screen.queryByText(/No failed runs/)).toBeNull();
  });

  it("forgets acceptance on agent changes even when switching back", async () => {
    const fetchMock = mockRemediationFetch();
    render(<RemediationPage />);
    await screen.findByText("Preview");
    await settleRemediationLoads(fetchMock);
    fireEvent.click(screen.getByText("Preview"));
    await screen.findByText("fix alpha");
    const agent = screen.getByLabelText("Agent for this failed run");
    fireEvent.change(agent, { target: { value: "jules_api" } });
    fireEvent.change(agent, { target: { value: "codex_cli" } });
    expect(screen.queryByText("fix alpha")).toBeNull();
    expect(screen.getByTestId("fix-failed-run")).toBeDisabled();
  });

  it("ignores a delayed preview that predates refresh", async () => {
    const fetchMock = mockRemediationFetch();
    render(<RemediationPage />);
    await screen.findByText("Preview");
    // Settle first so the mockImplementationOnce below is consumed by the
    // plan POST instead of a late registry-driven reload GET.
    await settleRemediationLoads(fetchMock);
    const preview = screen.getByText("Preview");
    let complete!: (value: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise<Response>(resolve => { complete = resolve; }));
    fireEvent.click(preview);
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByText("Preview").closest("button")).toBeEnabled());
    await act(async () => {
      complete(jsonResponse({ decision: { accepted: true, prompt_preview: "expired" } }));
    });
    expect(screen.queryByText("expired")).toBeNull();
    expect(screen.getByTestId("fix-failed-run")).toBeDisabled();
  });

  it("saves policy through the native route", async () => {
    const fetchMock = mockRemediationFetch();

    render(<RemediationPage />);

    await screen.findByText("Preview");
    fireEvent.click(screen.getByText("Loop guard"));
    const input = screen.getByDisplayValue("4");
    fireEvent.change(input, { target: { value: "7" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/agent-remediation/config",
        expect.objectContaining({ method: "PUT" }),
      ),
    );
  });

  it("previews and navigates to prefilled Staff Console with Fix this failed run (#1499)", async () => {
    const fetchMock = mockRemediationFetch();
    const assignMock = vi.fn();
    const originalLocation = window.location;
    // @ts-expect-error test override
    delete window.location;
    window.location = { ...originalLocation, assign: assignMock } as Location;

    try {
      render(<RemediationPage />);

      await screen.findByText("Manual Dispatch");
      await screen.findByText(/alpha · CI Standard · fix\/thing #4242/);
      await settleRemediationLoads(fetchMock);
      fireEvent.click(screen.getByText("Preview"));
      expect(await screen.findByText("fix alpha")).toBeInTheDocument();

      const fixButton = screen.getByRole("button", {
        name: /^Fix this failed run with /,
      });
      fireEvent.click(fixButton);

      expect(assignMock).toHaveBeenCalledWith(
        expect.stringContaining("kind=ci.remediate"),
      );
      expect(assignMock).toHaveBeenCalledWith(
        expect.stringContaining("repo=alpha"),
      );
      expect(assignMock).toHaveBeenCalledWith(
        expect.stringContaining("run_id=4242"),
      );
    } finally {
      window.location = originalLocation;
    }
  });

  it("keeps a preview clicked after the loads settle when the registry lands late (#5304 flake)", async () => {
    let finishRegistry!: () => void;
    const registryGate = new Promise<void>((resolve) => {
      finishRegistry = resolve;
    });
    let resolvePlan!: (value: Response) => void;
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation((input) => {
        const url = String(input);
        if (url.includes("/api/providers/registry")) {
          return registryGate.then(() => jsonResponse(registryPayload()));
        }
        if (url === "/api/agent-remediation/plan") {
          return new Promise<Response>((resolve) => {
            resolvePlan = resolve;
          });
        }
        return Promise.resolve(jsonResponse(endpointPayload(url)));
      });

    render(<RemediationPage />);
    await screen.findByText("Preview");
    // The registry — the load ordering that flaked the merge queue — lands
    // only now; its effect re-run must fully settle before the click.
    finishRegistry();
    await settleRemediationLoads(fetchMock);
    fireEvent.click(screen.getByText("Preview"));
    resolvePlan(
      jsonResponse({
        decision: {
          accepted: true,
          provider_id: "codex_cli",
          prompt_preview: "fix alpha",
        },
      }),
    );
    await flushAsync();
    expect(screen.getByText("fix alpha")).toBeVisible();
    // No queued invalidation may remain to wipe the accepted plan.
    await flushAsync();
    expect(screen.getByText("fix alpha")).toBeVisible();
    expect(screen.getByTestId("fix-failed-run")).toBeEnabled();
  });
});
