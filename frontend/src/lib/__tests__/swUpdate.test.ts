// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  getUpdateAvailable,
  installServiceWorkerUpdateMonitor,
  isSafeToAutoReload,
  resetUpdateAvailable,
  subscribeUpdateAvailable,
} from "../swUpdate";

function makeSw(controller: ServiceWorker | null = {} as ServiceWorker) {
  const target = new EventTarget();
  return {
    controller,
    addEventListener: target.addEventListener.bind(target),
    removeEventListener: target.removeEventListener.bind(target),
    fire: () => target.dispatchEvent(new Event("controllerchange")),
  };
}

describe("swUpdate (#5531)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetUpdateAvailable();
    document.body.innerHTML = "";
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
  });
  afterEach(() => { resetUpdateAvailable(); vi.useRealTimers(); vi.restoreAllMocks(); document.body.innerHTML = ""; });

  it("main.tsx does not emit persistent 'A dashboard update is ready.' toast spam", () => {
    const src = readFileSync(path.join(__dirname, "../../main.tsx"), "utf8");
    expect(src).not.toContain("A dashboard update is ready.");
    expect(src).not.toContain("New version");
    expect(src).toContain("installServiceWorkerUpdateMonitor");
  });

  it("deduplicates repeated controllerchange events with zero toast spam", () => {
    const sw = makeSw();
    const showToast = vi.fn();
    (window as unknown as { __toaster?: { showToast: typeof showToast } }).__toaster = { showToast };
    const reload = vi.fn();
    const sub = vi.fn();
    const unsub = subscribeUpdateAvailable(sub);
    const stop = installServiceWorkerUpdateMonitor({ serviceWorker: sw, reload, idleReloadMs: 60_000 });
    sw.fire(); sw.fire(); sw.fire();
    expect(getUpdateAvailable()).toBe(true);
    expect(sub).toHaveBeenCalledTimes(1);
    expect(showToast).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
    stop(); unsub();
    delete (window as unknown as { __toaster?: unknown }).__toaster;
  });

  it("ignores initial claim when controller starts null, then tracks updates", () => {
    const sw = makeSw(null);
    const stop = installServiceWorkerUpdateMonitor({ serviceWorker: sw, reload: vi.fn(), idleReloadMs: 60_000 });
    sw.fire();
    expect(getUpdateAvailable()).toBe(false);
    sw.fire();
    expect(getUpdateAvailable()).toBe(true);
    stop();
  });

  it("defers auto-reload while editing, then reloads once when idle and safe", () => {
    let vis: DocumentVisibilityState = "visible";
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => vis });
    const textarea = document.createElement("textarea");
    textarea.value = "unsaved draft";
    document.body.appendChild(textarea);
    expect(isSafeToAutoReload(document)).toBe(false);

    const sw = makeSw();
    const reload = vi.fn();
    const stop = installServiceWorkerUpdateMonitor({ serviceWorker: sw, reload, idleReloadMs: 10_000 });
    sw.fire();
    vis = "hidden";
    document.dispatchEvent(new Event("visibilitychange"));
    vi.advanceTimersByTime(15_000);
    expect(reload).not.toHaveBeenCalled();

    vis = "visible";
    textarea.value = "";
    window.dispatchEvent(new Event("pointerdown"));
    vi.advanceTimersByTime(7_000);
    expect(reload).not.toHaveBeenCalled();
    vi.advanceTimersByTime(3_000);
    expect(reload).toHaveBeenCalledTimes(1);
    stop();
  });
});
