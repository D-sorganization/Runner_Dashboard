/**
 * Quiet PWA update state and idle-safe auto-reload (#5531).
 * Pre: `serviceWorker` supports addEventListener/removeEventListener.
 * Inv: repeated `controllerchange` events never emit toasts/OS notifications
 *   and notify subscribers at most once per `false -> true` transition.
 * Post: `reload()` runs at most once and only when `isSafeToAutoReload(doc)` holds.
 */
export const DEFAULT_IDLE_RELOAD_MS = 5 * 60 * 1000;
const NON_TEXT_INPUTS = new Set(["button", "checkbox", "hidden", "image", "radio", "reset", "submit"]);
const ACTIVITY_EVENTS = ["pointerdown", "keydown", "scroll", "touchstart"] as const;

let updateAvailable = false;
const listeners = new Set<() => void>();

export const getUpdateAvailable = (): boolean => updateAvailable;
export function subscribeUpdateAvailable(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
export function markUpdateAvailable(): void {
  if (updateAvailable) return;
  updateAvailable = true;
  listeners.forEach((fn) => fn());
}
export function resetUpdateAvailable(): void {
  if (!updateAvailable) return;
  updateAvailable = false;
  listeners.forEach((fn) => fn());
}

function isEditable(el: Element | null): boolean {
  if (!el) return false;
  const tag = el.tagName.toUpperCase();
  if (tag === "TEXTAREA" || tag === "SELECT") return true;
  if (tag === "INPUT") return !NON_TEXT_INPUTS.has(((el as HTMLInputElement).type || "text").toLowerCase());
  return (el as HTMLElement).isContentEditable === true;
}

export function isSafeToAutoReload(doc: Document): boolean {
  if (isEditable(doc.activeElement) || doc.querySelector('dialog[open], [role="dialog"]')) return false;
  for (const field of doc.querySelectorAll("textarea, input")) {
    if (isEditable(field) && (field as HTMLInputElement | HTMLTextAreaElement).value.trim().length > 0) return false;
  }
  return true;
}

export interface InstallServiceWorkerUpdateMonitorOptions {
  serviceWorker: {
    controller?: ServiceWorker | null;
    addEventListener: (type: string, listener: EventListenerOrEventListenerObject) => void;
    removeEventListener: (type: string, listener: EventListenerOrEventListenerObject) => void;
  };
  targetWindow?: Pick<Window, "addEventListener" | "removeEventListener" | "setTimeout" | "clearTimeout">;
  targetDocument?: Document;
  reload?: () => void;
  idleReloadMs?: number;
}

export function installServiceWorkerUpdateMonitor(options: InstallServiceWorkerUpdateMonitorOptions): () => void {
  const {
    serviceWorker,
    targetWindow = window,
    targetDocument = document,
    reload = () => window.location.reload(),
    idleReloadMs = DEFAULT_IDLE_RELOAD_MS,
  } = options;
  let hadController = !("controller" in serviceWorker) || serviceWorker.controller !== null;
  let pendingUpdate = false;
  let reloaded = false;
  let idleTimer: ReturnType<typeof setTimeout> | undefined;

  const clearTimer = () => {
    if (idleTimer !== undefined) { targetWindow.clearTimeout(idleTimer); idleTimer = undefined; }
  };
  const tryReload = (): boolean => {
    if (!pendingUpdate || reloaded || !isSafeToAutoReload(targetDocument)) return false;
    reloaded = true;
    clearTimer();
    reload();
    return true;
  };
  const armTimer = () => {
    clearTimer();
    if (!pendingUpdate || reloaded || idleReloadMs <= 0) return;
    idleTimer = targetWindow.setTimeout(() => { idleTimer = undefined; if (!tryReload()) armTimer(); }, idleReloadMs);
  };
  const onVisibility = () => { if (targetDocument.visibilityState === "hidden") tryReload(); };
  const onActivity = () => { if (pendingUpdate && !reloaded) armTimer(); };
  const onControllerChange = () => {
    if (!hadController) { hadController = true; return; }
    if (pendingUpdate) return;
    pendingUpdate = true;
    markUpdateAvailable();
    if (targetDocument.visibilityState === "hidden" && tryReload()) return;
    armTimer();
  };

  serviceWorker.addEventListener("controllerchange", onControllerChange);
  targetDocument.addEventListener("visibilitychange", onVisibility);
  ACTIVITY_EVENTS.forEach((ev) => targetWindow.addEventListener(ev, onActivity, { passive: true }));
  return () => {
    clearTimer();
    serviceWorker.removeEventListener("controllerchange", onControllerChange);
    targetDocument.removeEventListener("visibilitychange", onVisibility);
    ACTIVITY_EVENTS.forEach((ev) => targetWindow.removeEventListener(ev, onActivity));
  };
}
