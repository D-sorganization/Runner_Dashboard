// @vitest-environment jsdom
/**
 * Ordering of a Remediation preview against the provider registry (#5319).
 *
 * The registry response is gated so each test chooses when it commits relative
 * to the Preview click and the plan response. A requested preview must render,
 * or say why it did not, unless the user voided it.
 */
import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ProviderRegistry } from "../../lib/useProviderRegistry";
import { parseRegistry } from "../../lib/useProviderRegistry";
import { RemediationPage } from "../RemediationPage";

// The real hook fetches once; `republish` lets a test commit a later registry.
const hook = vi.hoisted(() => ({
  republish: (_next: unknown): void => undefined,
}));

vi.mock("../../lib/useProviderRegistry", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../lib/useProviderRegistry")>();
  const { useState } = await import("react");
  return {
    ...actual,
    useProviderRegistry: () => {
      const result = actual.useProviderRegistry();
      const [next, setNext] = useState<ProviderRegistry | null>(null);
      hook.republish = (value) => setNext(value as ProviderRegistry);
      return next ? { ...result, registry: next } : result;
    },
  };
});

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason: Error) => void;
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

/** Registry in which exactly the named dashboard ids are selectable. */
function registryWith(...enabled: string[]) {
  return {
    schema_version: "1.0.0",
    providers: ["codex_cli", "claude_code_cli"].map((id) => ({
      id: id.replace(/_/g, "-"),
      dashboard_id: id,
      label: id,
      auth_mode: "subscription",
      resource: "runner",
      enabled: enabled.includes(id),
    })),
    auth_kinds: [],
    task_classes: [],
    capabilities: [],
  };
}

const BOTH = registryWith("codex_cli", "claude_code_cli");
const PLAN = { decision: { accepted: true, provider_id: "codex_cli", prompt_preview: "fix alpha" } };

const PAYLOADS: Record<string, unknown> = {
  "/api/agent-remediation/config": {
    policy: { default_provider: "codex_cli", workflow_type_rules: {} },
    providers: { codex_cli: { label: "Codex" }, claude_code_cli: { label: "Claude" } },
    availability: {},
  },
  "/api/agent-remediation/workflows": { workflows: [] },
  "/api/agent-remediation/history": { history: [] },
  "/api/runs/enriched?per_page=50": {
    runs: [
      {
        id: 4242,
        conclusion: "failure",
        name: "CI Standard",
        repository: { name: "alpha" },
        head_branch: "fix/thing",
        created_at: "2026-06-01T12:34:56Z",
      },
    ],
  },
  "/api/runs?per_page=30": { runs: [] },
};

let registryResponse: Deferred<Response>;
let planResponse: Deferred<Response>;
let fetchMock: ReturnType<typeof vi.spyOn>;

/** Run `step`, then let every already-settled promise and effect commit. */
async function settle(step: () => void): Promise<void> {
  await act(async () => {
    step();
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

const landRegistry = (body: unknown = BOTH) =>
  settle(() => registryResponse.resolve(json(body)));
const landPlan = () => settle(() => planResponse.resolve(json(PLAN)));
const planRequests = () =>
  fetchMock.mock.calls.filter(([url]: unknown[]) => url === "/api/agent-remediation/plan");
const agentPicker = () => screen.getByLabelText("Agent for this failed run");
const previewButton = () => screen.getByText("Preview").closest("button");

async function openPage() {
  const view = render(<RemediationPage />);
  await screen.findByText("Preview");
  await waitFor(() => expect(previewButton()).toBeEnabled());
  return view;
}

async function clickPreview(): Promise<void> {
  await settle(() => fireEvent.click(screen.getByText("Preview")));
  expect(planRequests()).toHaveLength(1);
}

beforeEach(() => {
  localStorage.clear();
  registryResponse = deferred<Response>();
  planResponse = deferred<Response>();
  fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    const url = String(input);
    if (url.includes("/api/providers/registry")) return registryResponse.promise;
    if (url === "/api/agent-remediation/plan") return planResponse.promise;
    if (!(url in PAYLOADS)) throw new Error("unexpected request " + url);
    return Promise.resolve(json(PAYLOADS[url]));
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("RemediationPage preview vs. provider registry ordering (#5319)", () => {
  it("C1: renders a preview when the registry lands after the click", async () => {
    await openPage();
    await clickPreview();
    await landRegistry();
    await landPlan();
    expect(screen.getByText("fix alpha")).toBeVisible();
    expect(screen.queryByText(/Preview discarded/)).toBeNull();
    expect(previewButton()).toBeEnabled();
  });

  it("C2: renders a preview when the registry landed before the click", async () => {
    await openPage();
    await landRegistry();
    await clickPreview();
    await landPlan();
    expect(screen.getByText("fix alpha")).toBeVisible();
  });

  it("C3: survives two registry commits with a single plan request", async () => {
    await openPage();
    await clickPreview();
    await landRegistry();
    await settle(() => hook.republish(parseRegistry(BOTH)));
    await landPlan();
    expect(screen.getAllByText("fix alpha")).toHaveLength(1);
    expect(planRequests()).toHaveLength(1);
  });

  it("C4: keeps a rendered plan when the registry lands late", async () => {
    await openPage();
    await clickPreview();
    await landPlan();
    expect(screen.getByText("fix alpha")).toBeVisible();
    await landRegistry();
    expect(screen.getByText("fix alpha")).toBeVisible();
    expect(screen.getByTestId("fix-failed-run")).toBeEnabled();
  });

  it("C5: never renders a plan after the user changes agent mid-flight", async () => {
    await openPage();
    await clickPreview();
    await settle(() => fireEvent.change(agentPicker(), { target: { value: "claude_code_cli" } }));
    await landRegistry();
    await landPlan();
    expect(screen.queryByText("fix alpha")).toBeNull();
    expect(screen.queryByText(/Preview discarded/)).toBeNull();
    expect(agentPicker()).toHaveValue("claude_code_cli");
    expect(screen.getByTestId("fix-failed-run")).toBeDisabled();
  });

  it("C5: keeps the agent the user picked, and its preview, when the registry lands", async () => {
    await openPage();
    await settle(() => fireEvent.change(agentPicker(), { target: { value: "claude_code_cli" } }));
    await clickPreview();
    await landRegistry();
    await landPlan();
    expect(agentPicker()).toHaveValue("claude_code_cli");
    expect(screen.getByText("fix alpha")).toBeVisible();
  });

  it.each(["in flight", "rendered"])(
    "C5: says why when the registry retires the agent of a preview %s",
    async (stage) => {
      await openPage();
      await clickPreview();
      if (stage === "rendered") await landPlan();
      await landRegistry(registryWith("claude_code_cli"));
      if (stage === "in flight") await landPlan();
      expect(screen.queryByText("fix alpha")).toBeNull();
      expect(screen.getByText(/Preview discarded: .*codex_cli.*claude_code_cli/)).toBeVisible();
      expect(agentPicker()).toHaveValue("claude_code_cli");
      expect(previewButton()).toBeEnabled();
    },
  );

  it("C6: unmounting mid-flight settles quietly", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const { unmount } = await openPage();
    await clickPreview();
    unmount();
    await landRegistry();
    await landPlan();
    expect(consoleError).not.toHaveBeenCalled();
    expect(screen.queryByText("fix alpha")).toBeNull();
  });

  it.each(["before", "after"])(
    "C7: shows the failure when the registry lands %s the plan request fails",
    async (order) => {
      await openPage();
      await clickPreview();
      if (order === "before") await landRegistry();
      await settle(() => planResponse.reject(new Error("planner offline")));
      if (order === "after") await landRegistry();
      expect(screen.getByText("planner offline")).toBeVisible();
      expect(screen.queryByText("fix alpha")).toBeNull();
      expect(previewButton()).toBeEnabled();
    },
  );
});
