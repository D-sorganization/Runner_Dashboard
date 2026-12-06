// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CodeRequestsPage } from "../CodeRequestsPage";
import { FeatureRequestsPage } from "../FeatureRequestsPage";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function jsonResponse(body: unknown, init?: ResponseInit): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
    ...init,
  });
}

function mockCodeRequestFetch() {
  return vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
    const url = String(input);
    if (url === "/api/repos") {
      return Promise.resolve(
        jsonResponse({ repos: ["Runner_Dashboard", { name: "Tools" }] }),
      );
    }
    if (url === "/api/code-requests") {
      return Promise.resolve(
        jsonResponse({
          requests: [
            {
              repository: "Runner_Dashboard",
              prompt: "Add native page",
              provider: "codex",
              created_at: "2026-06-15T00:00:00Z",
              votes: 2,
            },
          ],
        }),
      );
    }
    if (url === "/api/code-requests/templates") {
      if (init?.method === "POST") {
        expect(JSON.parse(String(init.body))).toMatchObject({
          name: "Reusable",
          prompt: "Make it native",
        });
        return Promise.resolve(jsonResponse({ status: "saved" }));
      }
      return Promise.resolve(
        jsonResponse({
          templates: [{ name: "Starter", prompt: "Template body" }],
          promptNotes: { notes: "Use TDD.", enabled: true },
        }),
      );
    }
    if (url === "/api/v1/staff/requests") {
      expect(init?.method).toBe("POST");
      expect(JSON.parse(String(init.body))).toMatchObject({
        kind: "code_request.dispatch",
        target: {
          repo: "Runner_Dashboard",
          ref: "main",
        },
        provider: "codex",
        // Prompt notes are prepended server-side (build_full_prompt), not here too (#1501).
        prompt: "Make it native",
      });
      return Promise.resolve(jsonResponse({ state: "executed", run_id: "run-cr-01" }));
    }
    if (url === "/api/settings/prompt-notes") {
      expect(init?.method).toBe("PUT");
      expect(JSON.parse(String(init.body))).toMatchObject({
        notes: "Use TDD. Keep it small.",
        enabled: true,
      });
      return Promise.resolve(jsonResponse({ status: "saved" }));
    }
    return Promise.reject(new Error("unexpected fetch " + url));
  });
}

describe("CodeRequestsPage", () => {
  it("loads repos, requests, templates, and prompt notes for the native route", async () => {
    const fetchMock = mockCodeRequestFetch();

    render(<CodeRequestsPage />);

    await waitFor(() =>
      expect(screen.getAllByText("Runner_Dashboard").length).toBeGreaterThan(0),
    );
    expect(screen.getByRole("option", { name: "Tools" })).toBeInTheDocument();
    expect(screen.getByText("Starter")).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.getByPlaceholderText(
          "Enter global prompt notes that will be auto-added to every dispatch…",
        ),
      ).toHaveValue("Use TDD."),
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/repos",
      expect.objectContaining({ headers: expect.any(Headers) }),
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/code-requests",
      expect.objectContaining({ headers: expect.any(Headers) }),
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/code-requests/templates",
      expect.objectContaining({ headers: expect.any(Headers) }),
    );
  });

  it("dispatches code requests through the work-request API", async () => {
    const fetchMock = mockCodeRequestFetch();

    render(<CodeRequestsPage />);
    await screen.findByText("Starter");

    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "Runner_Dashboard" } });
    fireEvent.change(selects[1], { target: { value: "codex" } });
    fireEvent.change(
      screen.getByPlaceholderText("Describe the code request to plan and execute…"),
      { target: { value: "Make it native" } },
    );
    fireEvent.click(screen.getByRole("button", { name: /Dispatch/i }));

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/v1/staff/requests",
        expect.anything(),
      ),
    );
    const call = fetchMock.mock.calls.find(([url]) => String(url) === "/api/v1/staff/requests");
    expect(JSON.parse(String(call?.[1]?.body)).prompt).toBe("Make it native");
  });

  it("reuses one Idempotency-Key when the same dispatch is submitted again (#4942)", async () => {
    const keys: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url === "/api/repos") return Promise.resolve(jsonResponse({ repos: ["Runner_Dashboard"] }));
      if (url === "/api/code-requests") return Promise.resolve(jsonResponse({ requests: [] }));
      if (url === "/api/code-requests/templates") {
        return Promise.resolve(jsonResponse({ templates: [], promptNotes: { notes: "", enabled: false } }));
      }
      if (url === "/api/v1/staff/requests") {
        keys.push(new Headers(init?.headers as HeadersInit).get("Idempotency-Key") ?? "");
        return Promise.resolve(
          new Response(JSON.stringify({ detail: "upstream_unavailable: hub offline" }), { status: 503 }),
        );
      }
      return Promise.reject(new Error("unexpected fetch " + url));
    });

    render(<CodeRequestsPage />);
    await waitFor(() => expect(screen.getAllByText("Runner_Dashboard").length).toBeGreaterThan(0));

    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "Runner_Dashboard" } });
    fireEvent.change(
      screen.getByPlaceholderText("Describe the code request to plan and execute…"),
      { target: { value: "Refactor the hub" } },
    );
    const dispatchButton = screen.getByRole("button", { name: /Dispatch/i });
    fireEvent.click(dispatchButton);

    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("upstream_unavailable"));
    expect(keys).toHaveLength(1);
    expect(keys[0]).not.toBe("");

    // Retrying one user action must replay the same key, or the hub records two dispatches.
    fireEvent.click(dispatchButton);
    await waitFor(() => expect(keys).toHaveLength(2));
    expect(keys[1]).toBe(keys[0]);
  });

  it("sends one request when Dispatch is clicked twice in a row (#4942)", async () => {
    let submits = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/repos") return Promise.resolve(jsonResponse({ repos: ["Runner_Dashboard"] }));
      if (url === "/api/code-requests") return Promise.resolve(jsonResponse({ requests: [] }));
      if (url === "/api/code-requests/templates") {
        return Promise.resolve(jsonResponse({ templates: [], promptNotes: { notes: "", enabled: false } }));
      }
      if (url === "/api/v1/staff/requests") {
        submits += 1;
        return Promise.resolve(jsonResponse({ state: "executed", run_id: "run-cr-once" }));
      }
      return Promise.reject(new Error("unexpected fetch " + url));
    });

    render(<CodeRequestsPage />);
    await waitFor(() => expect(screen.getAllByText("Runner_Dashboard").length).toBeGreaterThan(0));

    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "Runner_Dashboard" } });
    fireEvent.change(
      screen.getByPlaceholderText("Describe the code request to plan and execute…"),
      { target: { value: "Refactor the hub" } },
    );
    const dispatchButton = screen.getByRole("button", { name: /Dispatch/i });
    fireEvent.click(dispatchButton);
    fireEvent.click(dispatchButton);

    await waitFor(() => expect(submits).toBe(1));
  });

  it("sends the selected standards for the backend to inject", async () => {
    let capturedBody: { kind?: string; prompt?: string; standards?: string[] } | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url === "/api/repos") return Promise.resolve(jsonResponse({ repos: ["Runner_Dashboard"] }));
      if (url === "/api/code-requests") return Promise.resolve(jsonResponse({ requests: [] }));
      if (url === "/api/code-requests/templates") {
        return Promise.resolve(jsonResponse({ templates: [], promptNotes: { notes: "", enabled: false } }));
      }
      if (url === "/api/v1/staff/requests") {
        capturedBody = JSON.parse(String(init?.body));
        return Promise.resolve(jsonResponse({ state: "executed", run_id: "run-cr-std" }));
      }
      return Promise.reject(new Error("unexpected fetch " + url));
    });

    render(<CodeRequestsPage />);
    await waitFor(() => expect(screen.getAllByText("Runner_Dashboard").length).toBeGreaterThan(0));

    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "Runner_Dashboard" } });
    fireEvent.change(
      screen.getByPlaceholderText("Describe the code request to plan and execute…"),
      { target: { value: "Refactor architecture" } },
    );
    fireEvent.click(screen.getByRole("button", { name: /Toggle TDD coding standard/i }));
    fireEvent.click(screen.getByRole("button", { name: /Toggle DBC coding standard/i }));
    fireEvent.click(screen.getByRole("button", { name: /Dispatch/i }));

    await waitFor(() => expect(capturedBody).toBeDefined());
    expect(capturedBody.kind).toBe("code_request.dispatch");
    // The backend injects the standards text (one copy, shared with the legacy route); the client only names them.
    expect(capturedBody.prompt).toBe("Refactor architecture");
    expect(capturedBody.standards).toEqual(["tdd", "dbc"]);
  });

  it("surfaces classified error and keeps user input when dispatch fails", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url === "/api/repos") return Promise.resolve(jsonResponse({ repos: ["Runner_Dashboard"] }));
      if (url === "/api/code-requests") return Promise.resolve(jsonResponse({ requests: [] }));
      if (url === "/api/code-requests/templates") {
        return Promise.resolve(jsonResponse({ templates: [], promptNotes: { notes: "", enabled: false } }));
      }
      if (url === "/api/v1/staff/requests") {
        return Promise.resolve(
          new Response(JSON.stringify({ detail: "rate_limited: exceeded hourly allowance" }), { status: 429 }),
        );
      }
      return Promise.reject(new Error("unexpected fetch " + url));
    });

    render(<CodeRequestsPage />);
    await waitFor(() => expect(screen.getAllByText("Runner_Dashboard").length).toBeGreaterThan(0));

    const selects = screen.getAllByRole("combobox");
    fireEvent.change(selects[0], { target: { value: "Runner_Dashboard" } });
    const promptInput = screen.getByPlaceholderText("Describe the code request to plan and execute…");
    fireEvent.change(promptInput, { target: { value: "Don't lose this input" } });
    fireEvent.click(screen.getByRole("button", { name: /Dispatch/i }));

    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("rate_limited: exceeded hourly allowance"),
    );
    expect(promptInput).toHaveValue("Don't lose this input");
  });

  it("saves templates and prompt notes through canonical native endpoints", async () => {
    const fetchMock = mockCodeRequestFetch();

    render(<CodeRequestsPage />);
    await screen.findByText("Starter");

    fireEvent.change(
      screen.getByPlaceholderText("Describe the code request to plan and execute…"),
      { target: { value: "Make it native" } },
    );
    fireEvent.change(screen.getByPlaceholderText("Template name…"), {
      target: { value: "Reusable" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save Template" }));

    fireEvent.change(
      screen.getByPlaceholderText(
        "Enter global prompt notes that will be auto-added to every dispatch…",
      ),
      { target: { value: "Use TDD. Keep it small." } },
    );
    fireEvent.click(screen.getByRole("button", { name: "Save Notes" }));

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/code-requests/templates",
        expect.objectContaining({ method: "POST" }),
      ),
    );
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/settings/prompt-notes",
        expect.objectContaining({ method: "PUT" }),
      ),
    );
  });

  it("FeatureRequestsPage alias mounts identically", async () => {
    const fetchMock = mockCodeRequestFetch();

    render(<FeatureRequestsPage />);

    await waitFor(() =>
      expect(screen.getAllByText("Runner_Dashboard").length).toBeGreaterThan(0),
    );
    expect(screen.getByRole("option", { name: "Tools" })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/code-requests",
      expect.objectContaining({ headers: expect.any(Headers) }),
    );
  });
});
