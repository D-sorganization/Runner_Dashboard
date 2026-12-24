import { type RefObject, useEffect, useRef } from "react";
import { getFocusable } from "../primitives/focusable";

/** Keep a docked pane nonmodal. Only overlays own Tab and background scrolling. */
export function useDrawerFocus<T extends HTMLElement>(
  open: boolean,
  onClose: () => void,
  modal = true,
  trigger?: RefObject<HTMLElement | null>,
) {
  const panel = useRef<T>(null);
  const dismiss = useRef(onClose);
  useEffect(() => { dismiss.current = onClose; }, [onClose]);

  useEffect(() => {
    const root = panel.current;
    if (!open || !root) return;
    const active = document.activeElement;
    const opener = trigger?.current ?? (active instanceof HTMLElement ? active : null);
    const focusables = () => getFocusable(root).filter(el => el.tabIndex >= 0 && !el.closest("[hidden],[inert]"));
    const previous = document.body.style.overflow;
    const siblings: HTMLElement[] = [];

    // Global Help and command-palette shortcuts must not open a second overlay.
    const keepLocal = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        event.stopPropagation();
      } else if (event.key === "?") {
        event.stopPropagation();
      }
    };
    if (modal) {
      window.addEventListener("keydown", keepLocal, true);
      document.body.style.overflow = "hidden";
      for (let node: HTMLElement | null = root; node?.parentElement && node !== document.body; node = node.parentElement) {
        for (const el of node.parentElement.children) {
          if (el instanceof HTMLElement && el !== node && !el.inert && !el.matches("script,style,link,[data-drawer-backdrop]")) {
            el.inert = true;
            siblings.push(el);
          }
        }
      }
    }
    // Do not steal focus on first paint or reset it when a docked pane resizes.
    if (!root.contains(active) && (modal || active === trigger?.current)) focusables()[0]?.focus();
    const keydown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || (!modal && !root.contains(document.activeElement))) return;
      if (event.key === "Escape") {
        event.preventDefault();
        dismiss.current();
      }
      if (event.key !== "Tab" || !modal) return;
      const items = focusables();
      const first = items[0], last = items[items.length - 1];
      // A pointer click on plain text can focus the dialog itself.
      const focused = document.activeElement;
      if (focused === root || !root.contains(focused) || focused === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first)?.focus();
      }
    };
    window.addEventListener("keydown", keydown);
    return () => {
      window.removeEventListener("keydown", keydown);
      if (modal) {
        window.removeEventListener("keydown", keepLocal, true);
        document.body.style.overflow = previous;
        siblings.forEach(el => { el.inert = false; });
      }
      // A change of mode keeps the same pane mounted.
      if (!root.isConnected && opener?.isConnected) opener.focus();
    };
  }, [open, modal, trigger]);
  return panel;
}
