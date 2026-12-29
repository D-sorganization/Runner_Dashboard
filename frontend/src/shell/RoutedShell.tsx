/**
 * RoutedShell.tsx — the dashboard's single navigation source of truth
 * (issues #835, #831).
 *
 * The active tab is derived from the browser URL via React Router (see
 * `routing.ts`), so every `navRegistry` tab is a real, deep-linkable route:
 * operators can bookmark/share a tab and browser back/forward traverse tabs.
 * Selecting a tab navigates the URL; the URL is the state. This retires the
 * previous hand-rolled `window.location.pathname` + React-state navigation in
 * `main.tsx`.
 *
 * Every route renders a native page module on desktop and mobile; the legacy
 * App and its Classic layout were retired (#949, #1345). A mobile tab without
 * a dedicated mobile page renders its desktop page, which is responsive.
 *
 * Law of Demeter: the shell receives a flat `activeTab` string and an
 * `onSelectTab(tabId)` callback; it never reaches into router internals.
 */
import React, { useCallback } from "react";
import { useNavigate, useLocation } from "react-router-dom";
import { MobileShell, type TabId } from "./MobileShell";
import "../pages/Fleet/inventory.css";
import { DesktopShell } from "./DesktopShell";
import { ActiveProviderControl } from "./ActiveProviderControl";
import { HelpAbout } from "./HelpAbout";
import { introForTab } from "./intro";
import { retireLegacyLayoutPreference } from "./layoutFlag";
import { SessionExpiredHost } from "./SessionExpiredDialog";
import { buildShellActions } from "./shellActions";
import {
  DEFAULT_TAB_ID,
  normalizeTabId,
  pathnameToTabId,
  tabIdToPath,
  getTabRedirect,
} from "./routing";
import { NotFoundPanel } from "./NotFoundPanel";
import { useToast } from "../primitives/Toaster";
import { IntroHeader } from "../primitives/IntroHeader";
import { useSession } from "../hooks/useSession";
import { SessionIdentity } from "./SessionIdentity";
import { useProviderRegistry } from "../lib/useProviderRegistry";
import { useBreakpoint } from "../hooks/useBreakpoint";
import { ShellDensityControl } from "./ShellDensityControl";
import { ShellThemeControl } from "./ShellThemeControl";
import { AppUpdateBadge } from "./AppUpdateBadge";
import type { InFlightDispatch } from "../pages/Remediation/Mobile";
import { TabErrorBoundary } from "../primitives/TabErrorBoundary";
import { SkeletonCard } from "../primitives/Skeleton";
import { navItemById } from "./navRegistry";

const LazyMachinesPage = React.lazy(() =>
  import("../pages/Machines").then(({ MachinesPage }) => ({ default: MachinesPage })),
);
const LazyQueueTab = React.lazy(() =>
  import("../pages/Queue").then(({ QueueTab }) => ({ default: QueueTab })),
);
const LazyQueueMobile = React.lazy(() =>
  import("../pages/Queue").then(({ QueueMobile }) => ({ default: QueueMobile })),
);
const LazyOverviewPage = React.lazy(() => import("../pages/OverviewPage"));
const LazyAnalysisTab = React.lazy(() =>
  import("../pages/Analysis").then(({ AnalysisTab }) => ({ default: AnalysisTab })),
);
const LazyEventsTab = React.lazy(() =>
  import("../pages/Events").then(({ EventsTab }) => ({ default: EventsTab })),
);
const LazyCodeRequestsPage = React.lazy(() =>
  import("../pages/CodeRequestsPage").then(({ CodeRequestsPage }) => ({ default: CodeRequestsPage })),
);
const LazyRunnerSchedulePage = React.lazy(() =>
  import("../pages/RunnerSchedule").then(({ RunnerSchedulePage }) => ({ default: RunnerSchedulePage })),
);
const LazyRunnerAuditPage = React.lazy(() =>
  import("../pages/RunnerAudit").then(({ RunnerAuditPage }) => ({ default: RunnerAuditPage })),
);
const LazySettingsPage = React.lazy(() =>
  import("../pages/Settings/SettingsPage").then(({ SettingsPage }) => ({ default: SettingsPage })),
);
const LazyWorkflowsPage = React.lazy(() =>
  import("../pages/WorkflowsPage").then(({ WorkflowsPage }) => ({ default: WorkflowsPage })),
);
// #2990: mobile Fleet/Remediation views are lazy so they stay out of the entry chunk.
const LazyFleetMobile = React.lazy(() =>
  import("../pages/Fleet").then(({ FleetMobile }) => ({ default: FleetMobile })),
);
const LazyReportsMobile = React.lazy(() =>
  import("../pages/Reports").then(({ ReportsMobile }) => ({ default: ReportsMobile })),
);
const LazyRemediationMobile = React.lazy(() =>
  import("../pages/Remediation/Mobile").then(({ RemediationMobile }) => ({
    default: RemediationMobile,
  })),
);
const LazyRemediationPage = React.lazy(
  () => import("../pages/RemediationPage"),
);
const LazyStaffPage = React.lazy(() => import("../pages/Staff/StaffPage"));
const LazyStaffMobile = React.lazy(
  () => import("../pages/StaffConsole/Mobile"),
);
const LazyProjectsPage = React.lazy(() => import("../pages/ProjectsPage"));
const LazySecurityPage = React.lazy(() => import("../pages/Security/SecurityPage"));
const LazyFleetCommandPage = React.lazy(
  () => import("../pages/FleetCommand/FleetCommandPage"),
);
const LazyAgentBusPage = React.lazy(() => import("../pages/AgentBus/AgentBusPage"));
const LazyActivityPage = React.lazy(() => import("../pages/Activity/ActivityPage"));
const LazyLibraryPage = React.lazy(() => import("../pages/Library/LibraryPage"));
const LazyContextPage = React.lazy(() => import("../pages/Context/ContextPage"));
const LazyOperationsPage = React.lazy(
  () => import("../pages/Operations/OperationsPage"),
);
const LazyFleetOrchestrationPage = React.lazy(
  () => import("../pages/FleetOrchestrationPage"),
);
const LazyKanbanPage = React.lazy(() => import("../pages/Kanban/KanbanPage"));

/**
 * Persistent/global provider control for the shell topbar (#811). Fetches the
 * unified registry once and renders the always-visible ActiveProviderControl;
 * renders nothing until the registry is available so the topbar never flashes a
 * broken control. Clicking "Fix login" jumps to the Credentials section of Settings.
 */
function ShellActiveProvider({
  onRequestLogin,
}: {
  onRequestLogin: () => void;
}) {
  const { registry } = useProviderRegistry();
  if (!registry) return null;
  return (
    <ActiveProviderControl
      registry={registry}
      onRequestLogin={onRequestLogin}
    />
  );
}

function nativeDesktopTabContent(tabId: string, onThreadSelected?: (threadId: string, role: string) => void): React.ReactNode | null {
  switch (normalizeTabId(tabId)) {
    case "overview":
      return <LazyOverviewPage />;
    case "insights":
    case "analysis":
    case "reports":
      return <LazyAnalysisTab activeTab={tabId} />;
    case "operations":
    case "conductor":
    case "deployment":
    case "diagnostics":
    case "scheduled-jobs":
      return <LazyOperationsPage />;
    case "fleet-orchestration":
      return <LazyFleetOrchestrationPage />;
    case "runner-schedule":
      return <LazyRunnerSchedulePage />;
    case "events":
      return <LazyEventsTab />;
    case "code-requests":
    case "feature-requests":
      return <LazyCodeRequestsPage />;
    case "fleet-command":
      return <LazyFleetCommandPage />;
    case "agent-bus":
      return <LazyAgentBusPage />;
    case "activity":
      return <LazyActivityPage />;
    case "library":
      return <LazyLibraryPage />;
    case "context":
      return <LazyContextPage />;
    case "machines":
      return <LazyMachinesPage />;
    case "projects":
      return <LazyProjectsPage />;
    case "queue":
      return <LazyQueueTab />;
    case "remediation":
      return <LazyRemediationPage />;
    case "runner-audit":
      return <LazyRunnerAuditPage />;
    case "security":
      return <LazySecurityPage />;
    case "settings":
      return <LazySettingsPage />;
    case "staff":
      return <LazyStaffPage routeThreadId={new URLSearchParams(window.location.search).get("thread")} onThreadSelected={onThreadSelected} />;
    case "workflows":
      return <LazyWorkflowsPage />;
    case "kanban":
      return <LazyKanbanPage />;
    default:
      return null;
  }
}

/**
 * RoutedShell wires the shell to the URL: the active tab is read from the
 * `:tabId` route param (falling back to the default), and selecting a tab
 * navigates to that tab's canonical path. Because the URL is the single source
 * of truth, bookmarks and back/forward work for free.
 */
export function RoutedShell({
  isNotFoundRoute,
}: {
  isNotFoundRoute?: boolean;
} = {}) {
  const navigate = useNavigate();
  const location = useLocation();
  const { showToast } = useToast();

  const redirect = getTabRedirect(location.pathname);
  React.useEffect(() => {
    if (redirect) {
      const key = `redirect_toast_${redirect.to}`;
      let hasNotified = false;
      try {
        hasNotified = Boolean(sessionStorage.getItem(key));
        if (!hasNotified) sessionStorage.setItem(key, "1");
      } catch {
        // Storage unavailable
      }
      if (!hasNotified) {
        showToast(`${redirect.label} moved to ${redirect.to}`, {
          title: "Page Moved",
          variant: "info",
        });
      }
      navigate(redirect.to, { replace: true });
    }
  }, [redirect, navigate, showToast]);

  // The Classic layout is gone (#1345): drop a pinned preference, say so once.
  React.useEffect(() => {
    if (retireLegacyLayoutPreference()) {
      showToast(
        "Classic layout was retired; the dashboard always uses the current layout.",
        { title: "Layout", variant: "info" },
      );
    }
  }, [showToast]);

  const resolvedTab = isNotFoundRoute
    ? undefined
    : pathnameToTabId(location.pathname);

  const isNotFound = isNotFoundRoute || resolvedTab === undefined;
  const activeTab = resolvedTab ?? DEFAULT_TAB_ID;

  const onSelectTab = useCallback(
    (tabId: string) => {
      const destination = new URL(tabIdToPath(tabId), window.location.origin);
      const threadId = new URLSearchParams(window.location.search).get("thread");
      if (threadId) destination.searchParams.set("thread", threadId);
      navigate(`${destination.pathname}${destination.search}${destination.hash}`);
    },
    [navigate],
  );

  const onThreadSelected = useCallback(
    (threadId: string, role: string) => {
      const search = new URLSearchParams(location.search);
      search.set("role", role);
      search.set("thread", threadId);
      navigate({
        pathname: location.pathname,
        search: `?${search.toString()}`,
        hash: location.hash,
      });
    },
    [location.hash, location.pathname, location.search, navigate],
  );

  React.useEffect(() => {
    const onAssistantNavigate = (event: Event) => {
      const tabId = (event as CustomEvent<{ tabId?: unknown }>).detail?.tabId;
      // The shell is the navigation authority; ignore paths, URLs, and retired ids.
      if (typeof tabId === "string" && navItemById(tabId)) onSelectTab(tabId);
    };
    window.addEventListener("runner-dashboard:navigate", onAssistantNavigate);
    return () => window.removeEventListener("runner-dashboard:navigate", onAssistantNavigate);
  }, [onSelectTab]);

  // Anonymous local page usage telemetry (issue #1302 / SC-G1)
  React.useEffect(() => {
    if (!activeTab || isNotFound) return;
    try {
      fetch("/api/usage/page-view", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tab_id: activeTab,
          pathname:
            typeof window !== "undefined" ? window.location.pathname : undefined,
        }),
      }).catch(() => {
        // Non-blocking telemetry
      });
    } catch {
      // Non-blocking
    }
  }, [activeTab, isNotFound]);

  return (
    <>
      <AppShell
        activeTab={activeTab}
        routeHash={location.hash}
        onSelectTab={onSelectTab}
        onThreadSelected={onThreadSelected}
        isNotFound={isNotFound}
        unmatchedPath={location.pathname}
      />
      <SessionExpiredHost />
    </>
  );
}

/**
 * AppShell renders mobile or desktop chrome for the given active tab.
 * Navigation is delegated to `onSelectTab` (the router), so URL state remains
 * the single source of truth.
 */
export function AppShell({
  routeHash,
  activeTab,
  onSelectTab,
  onThreadSelected,
  isNotFound,
  unmatchedPath,
}: {
  routeHash?: string;
  activeTab: string;
  onSelectTab: (tabId: string) => void;
  onThreadSelected: (threadId: string, role: string) => void;
  isNotFound?: boolean;
  unmatchedPath?: string;
}) {
  const breakpoint = useBreakpoint();
  const isMobile = breakpoint !== "lg" && breakpoint !== "xl";

  // Reactive identity from GET /api/auth/me (#3232, #842).
  const session = useSession();
  const { refresh: refreshSession } = session;
  const { showToast } = useToast();

  // Per-tab intro header dismissal (#822).
  const [dismissedIntros, setDismissedIntros] = React.useState<
    Record<string, boolean>
  >({});
  const [mobileRemediationDispatches, setMobileRemediationDispatches] =
    React.useState<InFlightDispatch[]>([]);

  if (isMobile) {
    if (isNotFound) {
      return (
        <MobileShell
          currentTab="staff"
          onTabChange={(t) => onSelectTab(t)}
          onThreadSelected={onThreadSelected}
        >
          <NotFoundPanel
            path={unmatchedPath || "/"}
            onNavigateHome={() => onSelectTab("staff")}
          />
        </MobileShell>
      );
    }

    const mobileTab = normalizeTabId(activeTab) as TabId;
    const mobileTabContent = {
      overview: (
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          {routeHash === "#machines" ? <LazyOverviewPage inventoryOnly /> : (
            <>
              <LazyFleetMobile />
              <a className="inventory-link" href="/fleet#machines">Machine inventory</a>
            </>
          )}
        </React.Suspense>
      ),
      queue: (
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          <LazyQueueMobile />
        </React.Suspense>
      ),
      remediation: (
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          <LazyRemediationMobile
            inFlightDispatches={mobileRemediationDispatches}
            onAddInFlight={(dispatch) =>
              setMobileRemediationDispatches((prev) => [...prev, dispatch])
            }
          />
        </React.Suspense>
      ),
      reports: (
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          <LazyReportsMobile />
        </React.Suspense>
      ),
      insights: (
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          <LazyReportsMobile />
        </React.Suspense>
      ),
      staff: (
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          <LazyStaffMobile initialView="home" onThreadSelected={onThreadSelected} />
        </React.Suspense>
      ),
      "fleet-command": (
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          <LazyFleetCommandPage />
        </React.Suspense>
      ),
      // The legacy App has no projects case, so falling back rendered blank (#1345).
      projects: (
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          <LazyProjectsPage />
        </React.Suspense>
      ),
    } as Partial<Record<TabId, React.ReactNode>>;
    // Tabs without a dedicated mobile page render their (responsive) desktop page.
    const mobileFallback = mobileTabContent[mobileTab] ? null : (
      <TabErrorBoundary tabName={mobileTab} resetKey={mobileTab}>
        <React.Suspense fallback={<SkeletonCard lines={4} />}>
          {nativeDesktopTabContent(mobileTab, onThreadSelected) ?? (
            <NotFoundPanel
              path={unmatchedPath || "/"}
              onNavigateHome={() => onSelectTab("staff")}
            />
          )}
        </React.Suspense>
      </TabErrorBoundary>
    );

    return (
      <MobileShell
        currentTab={mobileTab}
        onTabChange={(t) => onSelectTab(t)}
        onThreadSelected={onThreadSelected}
        tabContent={mobileTabContent as Record<TabId, React.ReactNode>}
      >
        {mobileFallback}
      </MobileShell>
    );
  }

  const intro = introForTab(activeTab);
  const introNode =
    intro && !dismissedIntros[activeTab] ? (
      <IntroHeader
        title={intro.title}
        body={intro.body}
        onDismiss={() =>
          setDismissedIntros((prev) => ({ ...prev, [activeTab]: true }))
        }
      />
    ) : undefined;
  const navItem = navItemById(activeTab);
  const tabDisplayName = navItem ? navItem.label : activeTab;
  const nativeContent = nativeDesktopTabContent(activeTab, onThreadSelected);
  const wrappedContent = isNotFound ? (
    <NotFoundPanel
      path={unmatchedPath || "/"}
      onNavigateHome={() => onSelectTab("staff")}
    />
  ) : (
    <TabErrorBoundary tabName={tabDisplayName} resetKey={activeTab}>
      <React.Suspense
        fallback={
          <div
            role="status"
            aria-label={`Loading ${tabDisplayName}…`}
            className="tab-loading-skeleton"
            style={{ padding: 24, maxWidth: 1440, width: "100%", boxSizing: "border-box", margin: "0 auto" }}
          >
            <SkeletonCard lines={4} />
          </div>
        }
      >
        {nativeContent}
      </React.Suspense>
    </TabErrorBoundary>
  );

  return (
    <DesktopShell
      activeTabId={activeTab}
      onSelect={onSelectTab}
      onThreadSelected={onThreadSelected}
      actions={buildShellActions(session, refreshSession, () => {
        showToast("Could not sign out. Please try again.", { variant: "error" });
      })}
      helpAbout={<HelpAbout onNavigate={onSelectTab} />}
      intro={introNode}
      headerExtra={
        <>
          <AppUpdateBadge />
          <SessionIdentity session={session} />
          <ShellDensityControl />
          <ShellThemeControl />
          <ShellActiveProvider
            onRequestLogin={() => onSelectTab("credentials")}
          />
        </>
      }
    >
      {wrappedContent}
    </DesktopShell>
  );
}
