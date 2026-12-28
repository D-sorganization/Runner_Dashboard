import "@testing-library/jest-dom/vitest";
import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SessionExpiredDialog, SessionExpiredHost } from "../SessionExpiredDialog";
import { apiRequest } from "../../lib/api";
import { installFetchGuards } from "../../lib/fetchGuards";
import {
  SESSION_EXPIRED_EVENT,
  emitSessionExpired,
  resetSessionExpiredEpisode,
  shouldIgnoreUnauthorizedResponse,
  tryRefreshSession,
} from "../../lib/sessionExpired";

describe("SessionExpiredDialog", () => {
  const originalFetch = window.fetch;

  afterEach(() => {
    cleanup();
    resetSessionExpiredEpisode();
    window.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("renders as an accessible modal dialog and focuses the re-authenticate action", () => {
    render(<SessionExpiredDialog open onClose={vi.fn()} />);

    const dialog = screen.getByRole("dialog", { name: "Session Expired" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(dialog).toHaveAttribute("aria-describedby", "session-expired-dialog-description");
    expect(dialog.getAttribute("aria-labelledby")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Re-authenticate" })).toHaveAttribute(
      "data-touch-primitive",
      "TouchButton",
    );
  });

  it("closes when Escape is pressed", () => {
    const onClose = vi.fn();
    render(<SessionExpiredDialog open onClose={onClose} />);

    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("the shell host stays closed until a session-expired event (#1345)", () => {
    render(<SessionExpiredHost />);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    act(() => emitSessionExpired());

    expect(screen.getByRole("dialog", { name: "Session Expired" })).toBeInTheDocument();
  });

  it("mounts exactly once after repeated session-expired events", () => {
    render(<SessionExpiredHost />);

    act(() => {
      for (let i = 0; i < 10; i += 1) {
        emitSessionExpired();
      }
    });

    expect(screen.getAllByRole("dialog", { name: "Session Expired" })).toHaveLength(1);
  });

  it("does not classify auth probes or health checks as session expiry", () => {
    expect(shouldIgnoreUnauthorizedResponse("/api/auth/me")).toBe(true);
    expect(shouldIgnoreUnauthorizedResponse("/api/health")).toBe(true);
    expect(shouldIgnoreUnauthorizedResponse("/api/auth/refresh")).toBe(true);
    expect(shouldIgnoreUnauthorizedResponse("/api/runners")).toBe(false);
  });

  it("attempts a silent refresh before the dialog path is needed", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));

    await expect(tryRefreshSession(fetchMock as unknown as typeof window.fetch)).resolves.toBe(true);

    expect(fetchMock).toHaveBeenCalledWith("/api/auth/refresh", {
      method: "POST",
      credentials: "include",
      cache: "no-store",
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
  });

  it("emits one session-expired event across apiRequest polling 401s and stays dismissed until recovery", async () => {
    let authed = false;
    const fetchImpl = vi.fn().mockImplementation((url: string) => {
      if (url === "/api/auth/refresh") {
        return Promise.resolve(new Response(null, { status: 401 }));
      }
      if (authed) {
        return Promise.resolve(
          new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      return Promise.resolve(new Response(null, { status: 401 }));
    });
    const showToast = vi.fn();
    let eventCount = 0;
    const onExpired = () => {
      eventCount += 1;
    };
    window.addEventListener(SESSION_EXPIRED_EVENT, onExpired);

    installFetchGuards({
      emitSessionExpired,
      shouldIgnoreUnauthorizedResponse,
      tryRefreshSession,
      fetchImpl: fetchImpl as unknown as typeof window.fetch,
      getToaster: () => ({ showToast }),
      targetWindow: window,
    });

    try {
      render(<SessionExpiredHost />);

      await act(async () => {
        for (let i = 0; i < 5; i += 1) {
          await expect(apiRequest("/api/queue")).rejects.toThrow(/401/);
        }
      });

      expect(showToast).toHaveBeenCalledTimes(1);
      expect(eventCount).toBe(1);
      expect(screen.getByRole("dialog", { name: "Session Expired" })).toBeInTheDocument();

      fireEvent.keyDown(screen.getByRole("dialog", { name: "Session Expired" }), { key: "Escape" });
      expect(screen.queryByRole("dialog", { name: "Session Expired" })).not.toBeInTheDocument();

      await act(async () => {
        await expect(apiRequest("/api/queue")).rejects.toThrow(/401/);
      });
      expect(eventCount).toBe(1);
      expect(showToast).toHaveBeenCalledTimes(1);
      expect(screen.queryByRole("dialog", { name: "Session Expired" })).not.toBeInTheDocument();

      // Authenticated recovery resets the episode so a subsequent 401 reopens the dialog.
      authed = true;
      await act(async () => {
        await apiRequest("/api/queue");
      });

      authed = false;
      await act(async () => {
        await expect(apiRequest("/api/queue")).rejects.toThrow(/401/);
      });
      expect(showToast).toHaveBeenCalledTimes(2);
      expect(eventCount).toBe(2);
      expect(screen.getByRole("dialog", { name: "Session Expired" })).toBeInTheDocument();
    } finally {
      window.removeEventListener(SESSION_EXPIRED_EVENT, onExpired);
    }
  });
});
