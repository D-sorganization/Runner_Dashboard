/**
 * Adaptive desktop navigation (#5244).
 *
 * Renders entirely from the nav registry (DRY): one collapsible section per
 * group, every category as a nav button. Features:
 *  - active highlighting via aria-current="page";
 *  - per-group collapse, persisted to localStorage;
 *  - whole-sidebar collapse to an icon rail, persisted;
 *  - roving keyboard navigation (ArrowUp/Down) across visible items;
 *  - an accessible title/tooltip on every item (the registry tooltip);
 *  - a navigation landmark with an aria-label.
 *
 * LoD: the only inputs are the active tabId and an onSelect(tabId) callback —
 * the consumer never reaches into the registry itself.
 *
 * Fresh samples renew the queue timer even when the count is unchanged.
 */
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  NAV_GROUPS,
  itemsByGroup,
  navItemById,
  type NavItem,
} from "./navRegistry";
import { Tooltip } from "../primitives/Tooltip";
import { ConnectionIndicator } from "../primitives/ConnectionIndicator";

import { useThemeContext } from "../design/ThemeContext";
import { useVisibilityInterval } from "../hooks/useVisibilityInterval";
import "./rail.css";

function useQueueDepth() {
  const [sample, setSample] = useState({ depth: "…" });
  useEffect(() => {
    if (sample.depth === "—") return;
    const timer = window.setTimeout(() => setSample({ depth: "—" }), 60_000);
    return () => window.clearTimeout(timer);
  }, [sample]);
  const [tick, refresh] = React.useReducer(n => n + 1, 0);
  useVisibilityInterval(refresh, 30_000);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    fetch("/api/stats", { signal }).then(r => r.ok ? r.json() : null).then(stats => {
      const n = stats?.queued ?? stats?.queued_count;
      const depth = !stats?.stale && Number.isSafeInteger(n) && n >= 0 ? String(n) : "—";
      if (!signal.aborted) setSample({ depth });
    }).catch(() => { if (!signal.aborted) setSample({ depth: "—" }); });
    return () => controller.abort();
  }, [tick]);
  return sample.depth;
}

const COLLAPSED_GROUPS_KEY = "dashboard.sidebar.collapsedGroups";
const RAIL_COLLAPSED_KEY = "dashboard.sidebar.railCollapsed";
// Written only on a toggle: the old shell auto-wrote "false" on every mount.
const RAIL_CHOSEN_KEY = "dashboard.sidebar.railChosen";

export interface SidebarProps {
  /** tabId of the currently-active category. */
  activeTabId: string;
  /** Called with a NavItem.tabId when the user selects a category. */
  onSelect: (tabId: string) => void;
}

function readCollapsedGroups(): Set<string> {
  try {
    const raw = window.localStorage.getItem(COLLAPSED_GROUPS_KEY);
    if (!raw) return new Set();
    const arr = JSON.parse(raw);
    return Array.isArray(arr) ? new Set(arr.map(String)) : new Set();
  } catch {
    return new Set();
  }
}

function readRailCollapsed() {
  try {
    const value = window.localStorage.getItem(RAIL_COLLAPSED_KEY);
    if (value === "true") return true;
    if (value === "false" && window.localStorage.getItem(RAIL_CHOSEN_KEY)) return false;
  } catch { /* use the route default */ }
  return null;
}

export function Sidebar({ activeTabId, onSelect }: SidebarProps): React.ReactElement {
  const grouped = useMemo(() => itemsByGroup(), []);
  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(() =>
    readCollapsedGroups(),
  );
  const [preferred, setPreferred] = useState(readRailCollapsed);
  const railCollapsed = preferred ?? activeTabId === "kanban";
  const toggle = useRef<HTMLButtonElement>(null);
  const { mode, setMode } = useThemeContext();
  const depth = useQueueDepth();
  const badge = railCollapsed && Number(depth) > 99 ? "99+" : depth;
  const changeRail = useCallback(() => {
    setPreferred(!railCollapsed);
    try {
      localStorage.setItem(RAIL_COLLAPSED_KEY, String(!railCollapsed));
      localStorage.setItem(RAIL_CHOSEN_KEY, "true");
    } catch { /* session only */ }
    toggle.current?.focus();
  }, [railCollapsed]);
  const navRef = useRef<HTMLElement>(null);

  // Persist collapsed groups.
  useEffect(() => {
    try {
      window.localStorage.setItem(
        COLLAPSED_GROUPS_KEY,
        JSON.stringify([...collapsedGroups]),
      );
    } catch {
      /* storage unavailable — non-fatal */
    }
  }, [collapsedGroups]);

  useEffect(() => {
    const shortcut = (event: KeyboardEvent) => {
      if (event.key !== "[" || event.repeat || event.defaultPrevented ||
          event.altKey || event.metaKey || event.ctrlKey || event.shiftKey || event.isComposing) return;
      if (event.target instanceof Element && event.target.closest(
        'input, textarea, select, [contenteditable], [role="textbox"], [role="dialog"]')) return;
      if (document.querySelector('dialog[open], [aria-modal="true"]')) return;
      event.preventDefault();
      changeRail();
    };
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [changeRail]);

  const [closedHere, setClosedHere] = useState<string>();
  useEffect(() => setClosedHere(undefined), [activeTabId]);
  const toggleGroup = useCallback((groupId: string, open: boolean, active: boolean) => {
    if (active) setClosedHere(open ? groupId : undefined);
    setCollapsedGroups((prev) => {
      const next = new Set(prev);
      if (open) next.add(groupId);
      else next.delete(groupId);
      return next;
    });
  }, []);

  // Roving keyboard navigation across all currently-visible nav items.
  const handleItemKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLButtonElement>) => {
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      const nav = navRef.current;
      if (!nav) return;
      const items = Array.from(
        nav.querySelectorAll<HTMLButtonElement>('button[data-nav-item="true"]'),
      );
      const idx = items.indexOf(e.currentTarget);
      if (idx === -1) return;
      e.preventDefault();
      const delta = e.key === "ArrowDown" ? 1 : -1;
      const nextIdx = (idx + delta + items.length) % items.length;
      items[nextIdx]?.focus();
    },
    [],
  );

  const nodeName =
    typeof window !== "undefined" && window.location.hostname
      ? window.location.hostname
      : "localhost";

  const renderItem = (item: NavItem) => {
    const isActive = item.tabId === activeTabId;
    const queue = item.tabId === "queue";
    const Icon = item.Icon;
    const itemBtn = (
      <button
        type="button"
        data-nav-item="true"
        title={railCollapsed ? undefined : item.tooltip}
        aria-label={item.label}
        data-depth={queue ? badge : undefined}
        aria-description={queue ? (depth === "—" ? "Queue unavailable" : depth + " queued") : undefined}
        aria-current={isActive ? "page" : undefined}
        onClick={() => onSelect(item.tabId)}
        onKeyDown={handleItemKeyDown}
        style={{
          display: "flex",
          alignItems: "center",
          gap: 10,
          width: "100%",
          textAlign: "left",
          height: "var(--rail-row-height, 32px)",
          minHeight: queue ? "var(--rail-queue-height, 38px)" : "var(--rail-row-height, 32px)",
          boxSizing: "border-box",
          padding: railCollapsed ? 0 : "0 10px",
          justifyContent: railCollapsed ? "center" : "flex-start",
          margin: "var(--rail-row-gap, 1px) 0",
          borderRadius: 0,
          border: "none",
          borderLeft: isActive
            ? "2px solid currentColor"
            : "2px solid transparent",
          fontSize: "13.5px",
          fontWeight: isActive || queue ? 500 : 400,
          cursor: "pointer",
        }}
      >
        {!(queue && railCollapsed) && <Icon />}
        {!railCollapsed && (
          <span
            style={{
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            {item.label}
          </span>
        )}
      </button>
    );

    // The parent nav list uses role="list" (see below); axe-core's
    // `list` rule requires every direct child to carry role="listitem".
    // The button keeps its own button semantics inside the wrapper.
    return (
      <div role="listitem" key={item.id}>
        {railCollapsed ? (
          <Tooltip content={depth === "—" ? "Queue unavailable" : depth + " queued"} placement="right">
            {itemBtn}
          </Tooltip>
        ) : (
          itemBtn
        )}
      </div>
    );
  };

  return (
    <nav
      ref={navRef}
      className="desktop-rail"
      data-compact={railCollapsed}
      aria-label="Dashboard sections"
      style={{
        width: railCollapsed ? 44 : "var(--dn-w)",
        flex: "0 0 auto",
        height: "100%",
        boxSizing: "border-box",
        display: "flex",
        flexDirection: "column",
        background: "var(--bg-primary)",
        borderRight: "1px solid var(--border)",
        overflow: "hidden",
      }}
    >
      {/* Middle: Scrollable nav groups */}
      <div
        style={{
          flex: "1 1 auto",
          overflowY: "auto",
          overflowX: "hidden",
          padding: railCollapsed
            ? "16px 4px"
            : "var(--rail-padding, 22px) 8px var(--rail-padding, 16px)",
        }}
      >
        <div role="list">
          {!railCollapsed && renderItem(navItemById("overview")!)}
          {renderItem(navItemById("queue")!)}
        </div>
        {!railCollapsed && NAV_GROUPS.map((group) => {
          const items = grouped[group.id].filter(item => !["overview", "queue"].includes(item.tabId));
          const active = items.some(item => item.tabId === activeTabId);
          const isCollapsed = collapsedGroups.has(group.id) && (!active || closedHere === group.id);
          return (
            <div key={group.id} style={{ marginBottom: "var(--rail-group-gap, 8px)" }}>
                <button
                  type="button"
                  aria-expanded={!isCollapsed}
                  title={group.label}
                  data-active={active}
                  onClick={() => toggleGroup(group.id, !isCollapsed, active)}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    gap: 6,
                    width: "100%",
                    padding: "4px 8px",
                    border: "none",
                    background: "transparent",
                    color: active ? "inherit" : "var(--text-muted, #868e98)",
                    borderTop: "1px solid var(--border)",
                    fontSize: 11,
                    fontWeight: 600,
                    letterSpacing: "0.06em",
                    textTransform: "uppercase",
                    cursor: "pointer",
                  }}
                >
                  <svg
                    aria-hidden="true"
                    viewBox="0 0 24 24"
                    width="12"
                    height="12"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2.5"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    style={{
                      transform: isCollapsed ? "rotate(-90deg)" : undefined,
                    }}
                  >
                    <polyline points="6 9 12 15 18 9" />
                  </svg>
                  <span>{group.label}</span>
                  <span aria-hidden="true" style={{ marginLeft: "auto" }}>{items.length}</span>
                </button>
              {!isCollapsed && (
                <div role="list" style={{ marginTop: 2 }}>
                  {items.map(renderItem)}
                </div>
              )}
            </div>
          );
        })}
      </div>

      {/* Footer: Node hostname + ConnectionIndicator */}
      {!railCollapsed && <div
        data-testid="sidebar-footer"
        style={{
          flex: "0 0 auto",
          borderTop: "1px solid var(--border, #30363d)",
          padding: "8px 12px",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 6,
          background: "var(--bg-primary)",
          minHeight: 40,
          boxSizing: "border-box",
        }}
      >
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 6,
              minWidth: 0,
              flex: 1,
            }}
          >
            <span
              style={{
                width: 6,
                height: 6,
                borderRadius: "var(--radius-pill, 9999px)",
                background: "var(--accent-green, #3fb950)",
                flexShrink: 0,
              }}
              aria-hidden="true"
            />
            <span
              style={{
                fontSize: 12,
                color: "var(--text-muted, #868e98)",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                fontVariantNumeric: "tabular-nums",
              }}
              title={nodeName}
            >
              {nodeName}
            </span>
          </div>
        <ConnectionIndicator />
      </div>}
      <div className="rail-tools">
        <button type="button" title={"Theme: " + mode} aria-label={"Cycle theme: " + mode}
          onClick={() => setMode(mode === "system" ? "light" : mode === "light" ? "dark" : "system")}>
          <span className="rail-mode" aria-hidden="true" />{!railCollapsed && (mode === "system" ? "Auto" : mode)}
        </button>
        <button
          type="button"
          aria-label={railCollapsed ? "Expand sidebar" : "Collapse sidebar"}
          aria-expanded={!railCollapsed}
          ref={toggle}
          title={(railCollapsed ? "Expand" : "Collapse") + " sidebar ([)"}
          onClick={changeRail}
        >
          <svg
            aria-hidden="true"
            viewBox="0 0 24 24"
            width="16"
            height="16"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            style={{ transform: railCollapsed ? "rotate(180deg)" : undefined }}
          >
            <polyline points="15 18 9 12 15 6" />
          </svg>
        </button>
      </div>

    </nav>
  );
}
