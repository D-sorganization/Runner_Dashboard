import { useEffect, useRef } from "react";
import { getFocusable } from "../primitives/focusable";

/** Keep a docked pane nonmodal. Only overlays own Tab and background scrolling. */
export function useDrawerFocus<T extends HTMLElement>(
  open: boolean,
  onClose: () => void,
  dockable = false,
) {
  const panel = useRef<T>(null);
  const dismiss = useRef(onClose);
  useEffect(() => { dismiss.current = onClose; }, [onClose]);

  useEffect(() => {
    const root = panel.current;
    if (!open || !root) return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const media = dockable ? window.matchMedia?.("(max-width: 1280px)") : undefined;
    const modal = () => !dockable || !!media?.matches;
    const focusables = () => getFocusable(root).filter(el => el.tabIndex >= 0 && !el.closest("[hidden],[inert]"));
    let unlock: (() => void) | undefined;

    function adapt() {
      if (!modal()) {
        unlock?.();
        unlock = undefined;
        return;
      }
      if (unlock) return;
      const previous = document.body.style.overflow;
      document.body.style.overflow = "hidden";
      const siblings: HTMLElement[] = [];
      for (let node: HTMLElement | null = panel.current; node?.parentElement && node !== document.body; node = node.parentElement) {
        for (const el of node.parentElement.children) {
          if (el instanceof HTMLElement && el !== node && !el.inert && !el.matches("script,style,link,[data-drawer-backdrop]")) {
            el.inert = true;
            siblings.push(el);
          }
        }
      }
      unlock = () => {
        document.body.style.overflow = previous;
        siblings.forEach(el => { el.inert = false; });
      };
      focusables()[0]?.focus();
    }
    adapt();
    // A pane visible on first paint must not steal focus from the conversation.
    if (!modal() && opener?.matches('[aria-expanded="true"]')) focusables()[0]?.focus();
    const keydown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || (!modal() && !root.contains(document.activeElement))) return;
      if (event.key === "Escape") {
        event.preventDefault();
        dismiss.current();
      }
      if (event.key !== "Tab" || !modal()) return;
      const items = focusables();
      const first = items[0], last = items[items.length - 1];
      if (!root.contains(document.activeElement) || document.activeElement === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    };
    media?.addEventListener?.("change", adapt);
    window.addEventListener("keydown", keydown);
    return () => {
      media?.removeEventListener?.("change", adapt);
      window.removeEventListener("keydown", keydown);
      unlock?.();
      if (opener?.isConnected && (modal() || opener.hasAttribute("aria-expanded"))) opener.focus();
    };
  }, [open, dockable]);
  return panel;
}
