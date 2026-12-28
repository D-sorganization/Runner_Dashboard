// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppUpdateBadge } from "../AppUpdateBadge";
import { markUpdateAvailable, resetUpdateAvailable } from "../../lib/swUpdate";

describe("AppUpdateBadge (#5531)", () => {
  beforeEach(() => resetUpdateAvailable());
  afterEach(() => { cleanup(); resetUpdateAvailable(); vi.restoreAllMocks(); });

  it("stays hidden until ready, then shows one quiet reload badge (desktop + drawer)", () => {
    const onReload = vi.fn();
    const { container, rerender } = render(<AppUpdateBadge onReload={onReload} />);
    expect(container.firstChild).toBeNull();
    act(() => { markUpdateAvailable(); markUpdateAvailable(); });
    expect(screen.getAllByTestId("app-update-badge")).toHaveLength(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("app-update-badge"));
    expect(onReload).toHaveBeenCalledTimes(1);

    rerender(<AppUpdateBadge variant="drawer" onReload={onReload} />);
    fireEvent.click(screen.getByTestId("app-update-badge"));
    expect(onReload).toHaveBeenCalledTimes(2);
  });
});
