"""Static source integrity checks for frontend/index.html.

These tests do not execute JavaScript — they assert that the compiled single-file
frontend contains the structural markers expected by the dashboard design contract.
"""

from __future__ import annotations  # noqa: E402

import json
import re  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

_FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
_HTML_SHELL = _FRONTEND_DIR / "index.html"
_SRC_DIR = _FRONTEND_DIR / "src"
_FETCH_GUARDS = _SRC_DIR / "lib" / "fetchGuards.ts"
_MAIN_TSX = _SRC_DIR / "main.tsx"
_QUEUE_INDEX = _SRC_DIR / "pages" / "Queue" / "index.tsx"
_FLEET_TAB = _SRC_DIR / "pages" / "FleetTab.tsx"
_REMEDIATION_TAB = _SRC_DIR / "pages" / "RemediationTab.tsx"
_NAV_REGISTRY = _SRC_DIR / "shell" / "navRegistry.ts"
_ROUTED_SHELL = _SRC_DIR / "shell" / "RoutedShell.tsx"
_PUSH_SETTINGS = _FRONTEND_DIR / "src" / "pages" / "PushSettings.tsx"
_DESIGN_DIR = _FRONTEND_DIR / "src" / "design"
_PRIMITIVES_DIR = _FRONTEND_DIR / "src" / "primitives"
_AUDIT_CLOSEOUT = Path(__file__).parent.parent / "docs" / "operations" / "2026-06-15-audit-closeout.md"


def _read_index() -> str:
    """Return concatenated runtime frontend source.

    The dashboard has been decomposed from one legacy/App.tsx monolith into
    Vite source modules. Static integrity checks should follow the runtime
    source graph rather than a stale single-file assumption.
    """
    parts: list[str] = []
    for path in sorted(_SRC_DIR.rglob("*")):
        if path.suffix not in {".ts", ".tsx"}:
            continue
        rel_parts = set(path.relative_to(_SRC_DIR).parts)
        if "__tests__" in rel_parts:
            continue
        parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def _read_html_shell() -> str:
    return _HTML_SHELL.read_text(encoding="utf-8")


def _index_lines() -> list[str]:
    return _read_index().splitlines()


def _read_css() -> str:
    return (_FRONTEND_DIR / "src" / "index.css").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Required tab/component function markers
# ---------------------------------------------------------------------------

_REQUIRED_FUNCTIONS = [
    "function FleetTab",
    "function HistoryTab",
    "function QueueTab",
    "function MachinesTab",
    "function TestsTab",
    "function StatsTab",
    "function ReportsTab",
    "function ScheduledJobs",
    "class LocalAppsTab",
    "function RemediationTab",
    "function WorkflowsTab",
    "function CredentialsTab",
    "function CodeRequestsTab",
    "function FeatureRequestsTab",
    "function FleetOrchestrationTab",
    # DashboardHelp lived only in the orphaned AssistantSidebar, retired with
    # assistant chat (#1330) and deleted in #2820.
]

# RunnerPlanTab is not yet implemented in the frontend; tracked for a future PR.
_XFAIL_FUNCTIONS = [
    "function RunnerPlanTab",
]


@pytest.mark.parametrize("marker", _REQUIRED_FUNCTIONS)
def test_required_function_present(marker: str) -> None:
    content = _read_index()
    assert marker in content, f"Expected '{marker}' in frontend/index.html"


@pytest.mark.xfail(reason="RunnerPlanTab not yet implemented in frontend/index.html", strict=True)
def test_runner_plan_tab_present() -> None:
    content = _read_index()
    assert "function RunnerPlanTab" in content


# ---------------------------------------------------------------------------
# HeavyTestsTab must NOT appear
# ---------------------------------------------------------------------------


def test_heavy_tests_tab_absent() -> None:
    content = _read_index()
    assert "HeavyTestsTab" not in content, "HeavyTestsTab was found — use TestsTab instead"


# ---------------------------------------------------------------------------
# TestsTab specifically (not HeavyTestsTab)
# ---------------------------------------------------------------------------


def test_tests_tab_function_present() -> None:
    content = _read_index()
    assert "function TestsTab" in content


def test_tests_tab_rerun_checks_response_ok_before_triggered_state() -> None:
    content = _read_index()
    rerun_start = content.index('legacyFetch("/api/tests/rerun"')
    triggered_state = content.index('[repo]: "triggered"', rerun_start)
    rerun_block = content[rerun_start:triggered_state]

    assert "if (!r.ok)" in rerun_block
    assert 'throw new Error("rerun failed")' in rerun_block


def test_legacy_app_is_retired() -> None:
    """The legacy App and its Classic layout are gone; nothing imports ``legacy/`` (#1345)."""
    assert not (_SRC_DIR / "legacy").exists()
    for path in _SRC_DIR.rglob("*.ts*"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"""from ["'][./]*legacy/""", text), f"{path} imports from legacy/"


def test_dead_frontend_code_retired_issue_1346() -> None:
    """Never-mounted primitives, dead schemas, and legacy-only pages are retired (#1346)."""
    dead_files = [
        _SRC_DIR / "pages" / "QuickDispatch.tsx",
        _SRC_DIR / "primitives" / "AlertsCenter.tsx",
        _SRC_DIR / "lib" / "alertAck.ts",
        _SRC_DIR / "lib" / "schemas" / "dispatch.ts",
        _SRC_DIR / "primitives" / "DataTable.tsx",
        _SRC_DIR / "primitives" / "OfflineQueueIndicator.tsx",
        _SRC_DIR / "primitives" / "CredentialKeyModal.tsx",
        _SRC_DIR / "primitives" / "SaveIndicator.tsx",
    ]
    for path in dead_files:
        assert not path.exists(), f"Expected dead file {path.name} to be removed"

    # Primitives barrel does not re-export dead components
    primitives_index = (_PRIMITIVES_DIR / "index.ts").read_text(encoding="utf-8")
    assert "AlertsCenter" not in primitives_index
    assert "DataTable" not in primitives_index
    assert "OfflineQueueIndicator" not in primitives_index
    assert "CredentialKeyModal" not in primitives_index
    assert "SaveIndicator" not in primitives_index

    # Nothing in frontend/src imports dead components or modules
    dead_import_patterns = [
        re.compile(r"""from ["'][./]*primitives/AlertsCenter["']"""),
        re.compile(r"""from ["'][./]*pages/QuickDispatch["']"""),
        re.compile(r"""from ["'][./]*lib/alertAck["']"""),
        re.compile(r"""from ["'][./]*lib/schemas/dispatch["']"""),
    ]
    for path in _SRC_DIR.rglob("*.ts*"):
        text = path.read_text(encoding="utf-8")
        for pattern in dead_import_patterns:
            assert not pattern.search(text), f"{path} imports dead module matching {pattern.pattern}"


def test_fleet_and_remediation_tabs_are_page_modules() -> None:
    """Fleet and Remediation are page modules (#949)."""
    fleet_page = _FLEET_TAB.read_text(encoding="utf-8")
    remediation_page = _REMEDIATION_TAB.read_text(encoding="utf-8")

    assert "export function FleetTab" in fleet_page
    assert "export function RemediationTab" in remediation_page


def test_runner_facing_tables_use_sortable_headers() -> None:
    content = _read_index()

    assert "function SortTh" in content
    assert "function sortRows" in content
    assert 'sortKey: "runner"' in content
    assert 'sortKey: "waiting"' in content or 'sortKey="waiting"' in content
    assert 'sortKey: "machine"' in content
    assert 'sortKey: "when"' in content


def test_fleet_tab_has_mobile_kpi_and_status_filter_slice() -> None:
    content = _read_index()

    assert "fleet-mobile-kpis" in content
    assert "fleet-status-strip" in content
    assert "Runner status filters" in content
    assert 'filter === "online"' in content
    assert 'filter === "busy"' in content
    assert 'filter === "offline"' in content


def test_queue_tab_has_mobile_health_cards_and_confirmed_cancel_slice() -> None:
    content = _read_index()

    assert "Queue health summary" in content
    assert "Stale queued runs" in content
    assert "mobile-run-card" in content
    assert "Confirm cancel (1)" in content
    assert "waitingSeconds(r) > 300" in content


def test_workflows_filters_persist_in_session_storage() -> None:
    content = _read_index()

    assert "workflowsMobileFilters" in content
    assert "sessionStorage.getItem" in content
    assert "sessionStorage.setItem" in content
    assert "mobile-workflow-filters" in content


# ---------------------------------------------------------------------------
# dangerouslySetInnerHTML safety check
# ---------------------------------------------------------------------------


def test_dangerous_set_inner_html_sanitized() -> None:
    """Every dangerouslySetInnerHTML usage must be paired with DOMPurify.sanitize,
    a known-safe wrapper (renderMarkdown), or an explicit safety comment."""
    lines = _index_lines()
    violations: list[int] = []
    for lineno, line in enumerate(lines):
        if "dangerouslySetInnerHTML" not in line:
            continue
        window_start = max(0, lineno - 5)
        window_end = min(len(lines), lineno + 6)
        window = "\n".join(lines[window_start:window_end])
        has_sanitize = "DOMPurify.sanitize" in window
        has_safe_wrapper = "renderMarkdown" in window  # renderMarkdown internally calls DOMPurify
        has_safe_comment = re.search(r"//.*safe|//.*sanitize|//.*trusted", window, re.IGNORECASE) is not None
        if not (has_sanitize or has_safe_wrapper or has_safe_comment):
            violations.append(lineno + 1)
    assert not violations, (
        f"dangerouslySetInnerHTML at line(s) {violations} has no DOMPurify.sanitize, "
        "renderMarkdown wrapper, or safety comment"
    )


def test_domPurify_loaded_in_html() -> None:
    """DOMPurify CDN script must be present so renderMarkdown can sanitize."""
    content = _read_index()
    assert "DOMPurify" in content, "DOMPurify must be loaded in index.html"


# ---------------------------------------------------------------------------
# Icons helper must expose I.play, I.flask, and I.activity
# ---------------------------------------------------------------------------


def test_icons_helper_has_play() -> None:
    content = _read_index()
    assert "I.play" in content


def test_icons_helper_has_flask() -> None:
    content = _read_index()
    assert "I.flask" in content


def test_icons_helper_has_activity() -> None:
    content = _read_index()
    assert "I.activity" in content


def test_issues_source_filter_persists_and_fetches_source_param() -> None:
    content = _read_index()
    assert "issuesSourceFilter" in content
    assert "/api/issues?limit=2000&source=" in content
    assert "/api/linear/workspaces" in content


def test_credentials_tab_is_probe_only_without_set_key_flow() -> None:
    credentials_page = (_FRONTEND_DIR / "src" / "pages" / "CredentialsPage.tsx").read_text(encoding="utf-8")
    assert 'legacyFetch("/api/credentials"' in credentials_page
    assert "/api/credentials/set-key" not in credentials_page
    assert "Set API key" not in credentials_page


def test_mobile_credentials_tab_is_locked_and_webauthn_gated() -> None:
    content = _read_index()
    assert "mobile-credentials-lock" in content
    assert "Show credentials" in content
    assert "/api/auth/webauthn/assert/begin" in content
    assert "/api/auth/webauthn/assert/complete" in content
    assert 'userVerification: "required"' in content
    assert "Credentials re-locked after 60 seconds." in content
    assert "Credentials re-locked when the tab lost focus." in content


def test_mobile_credentials_are_probe_only_without_key_mutation_sheet() -> None:
    credentials_page = (_FRONTEND_DIR / "src" / "pages" / "CredentialsPage.tsx").read_text(encoding="utf-8")
    action_sheet = (_FRONTEND_DIR / "src" / "pages" / "Credentials" / "CredentialActionSheet.tsx").read_text(
        encoding="utf-8",
    )
    assert "mobile-credentials-sheet" not in credentials_page
    assert "onSetKey" not in credentials_page
    assert "/api/credentials/set-key" not in action_sheet


def test_credentials_api_is_excluded_from_frontend_cache_contract() -> None:
    content = _FETCH_GUARDS.read_text(encoding="utf-8")
    main_tsx = _MAIN_TSX.read_text(encoding="utf-8")
    assert "SERVICE_WORKER_CACHE_DENYLIST" in content
    assert "/^\\/api\\/credentials(?:\\/|$)/" in content
    assert "shouldBypassServiceWorkerCache(url)" in content
    assert 'cache: "no-store"' in content
    assert "installFetchGuards({" in main_tsx  # installed for every layout (#1345)
    assert "navigator.serviceWorker" not in content


def test_mobile_remediation_three_tap_slice_markers_present() -> None:
    content = _read_index()
    assert "remediation-mobile-tabs" in content
    assert "mobile-remediation-sheet" in content
    assert "Dispatch submitted for " in content
    assert "Waiting for agent heartbeat." in content
    assert "Open on desktop" in content
    assert "Preview safety plan" in content


def test_maxwell_dashboard_tab_retired() -> None:
    """SC-G6 (#1338): Maxwell nav/page modules are removed; chat is Staff-only."""
    nav_data = (_SRC_DIR / "shell" / "navRegistryData.ts").read_text(encoding="utf-8")
    content = _read_index()
    assert 'id: "maxwell"' not in nav_data
    assert "export function MaxwellPage" not in content
    assert "export function MaxwellMobile" not in content


def test_mobile_read_mostly_reports_assessments_feature_requests_markers_present() -> None:
    content = _read_index()
    assert "reports-shell" in content
    assert "reports-sidebar" in content
    assert "reports-reader" in content
    assert "report-open-raw" in content
    assert "projects-assessment-history" in content
    assert "assessment-score" in content
    assert "feature-request-mobile-list" in content
    assert "feature-request-mobile-card" in content
    assert "Feature request history" in content
    assert "requestVoteCount" in content


def test_mobile_a11y_hit_target_token_is_enforced() -> None:
    content = _read_css()

    assert "--mobile-hit-target: 44px;" in content
    assert "@media (max-width: 768px)" in content
    for selector in [
        ".btn",
        ".tab-btn",
        ".subtab",
        ".report-item",
        ".form-input",
        ".form-select",
        ".search-bar",
        ".mobile-workflow-filters input",
        ".mobile-workflow-filters select",
    ]:
        assert selector in content
    assert content.count("min-height: var(--mobile-hit-target);") >= 2


def test_mobile_viewport_meta_allows_user_zoom() -> None:
    content = _read_html_shell()

    assert 'name="viewport"' in content
    assert 'content="width=device-width, initial-scale=1.0, viewport-fit=cover"' in content
    assert "maximum-scale" not in content
    assert "user-scalable=no" not in content


def test_mobile_viewport_meta_covers_safe_areas() -> None:
    """viewport-fit=cover is required for env(safe-area-inset-*) to resolve to
    the real notch/home-indicator insets in standalone PWA mode (#3751) —
    without it, those env() values are always 0 even though the bottom tab
    bar and FAB already rely on them."""
    content = _read_html_shell()

    assert "viewport-fit=cover" in content


def test_mobile_a11y_reduced_motion_contract_is_static_guarded() -> None:
    css = _read_css()
    js = _read_index()

    assert "@media (prefers-reduced-motion: reduce)" in css
    assert "animation-duration: 0.01ms !important;" in css
    assert "animation-iteration-count: 1 !important;" in css
    assert "transition-duration: 0.01ms !important;" in css
    assert "function prefersReducedMotion()" in js
    assert 'window.matchMedia("(prefers-reduced-motion: reduce)")' in js
    # Live JS motion guard (Staff Console thread scroll); the old sidebar
    # width-transition guard was deleted with AssistantSidebar (#2820).
    assert 'prefersReducedMotion() ? "auto" : "smooth"' in js


def test_mobile_a11y_dialogs_and_sections_are_labelled() -> None:
    content = _read_index()

    for label in [
        "Runner status filters",
        "Mobile runner monitoring cards",
        "Queue health summary",
        "Stale queued runs",
        "Mobile remediation dispatch",
        "Feature request history",
    ]:
        assert f'"aria-label": "{label}"' in content or f'aria-label="{label}"' in content
    assert (content.count('"aria-modal": "true"') + content.count('aria-modal="true"')) >= 2


def test_mobile_design_token_modules_exist() -> None:
    for name in ["tokens.ts", "breakpoints.ts", "type.ts", "motion.ts"]:
        assert (_DESIGN_DIR / name).exists(), f"Missing mobile design module {name}"


def test_mobile_design_tokens_mirror_runtime_css_contract() -> None:
    runtime = _read_css()
    tokens = (_DESIGN_DIR / "tokens.ts").read_text(encoding="utf-8")

    source = _FRONTEND_DIR.parent / "docs/design/rams-editorial/tokens.json"
    graphite = json.loads(source.read_text(encoding="utf-8"))["dark"]
    for css_name, prop, key in [
        ("--bg-primary", "bgPrimary", "bg"),
        ("--bg-secondary", "bgSecondary", "sf"),
        ("--bg-card", "bgCard", "sf"),
        ("--text-primary", "textPrimary", "ink"),
        ("--text-secondary", "textSecondary", "ink2"),
    ]:
        assert f"{css_name}: {graphite[key]};" in runtime.split("}", 1)[0]
        assert f"{prop}: rams.dark.{key}," in tokens

    for css_name, value in [
        ("--accent-blue", "#58a6ff"),
        ("--accent-green", "#3fb950"),
        ("--accent-red", "#f85149"),
        ("--mobile-hit-target", "44px"),
    ]:
        assert f"{css_name}: {value};" in runtime
        assert value in tokens

    assert "comfortableHitTarget" in tokens
    assert "48px" in tokens
    assert "toCssVariables" in tokens


def test_mobile_breakpoint_and_motion_contract_modules_are_static_guarded() -> None:
    breakpoints = (_DESIGN_DIR / "breakpoints.ts").read_text(encoding="utf-8")
    motion = (_DESIGN_DIR / "motion.ts").read_text(encoding="utf-8")

    for marker in ["xs", "sm", "md", "lg", "xl", "isMobile", "useBreakpoint", "375", "412"]:
        assert marker in breakpoints
    for marker in [
        "prefers-reduced-motion: reduce",
        "animation-duration: 0.01ms !important;",
        "transition-duration: 0.01ms !important;",
        "prefersReducedMotion",
        'window.matchMedia("(prefers-reduced-motion: reduce)")',
    ]:
        assert marker in motion


def test_mobile_design_docs_cover_native_shell_and_tokens() -> None:
    docs_dir = Path(__file__).parent.parent / "docs"
    native_shell = (docs_dir / "mobile-native-shell.md").read_text(encoding="utf-8")
    design_system = (docs_dir / "mobile-design-system.md").read_text(encoding="utf-8")

    assert "Capacitor" in native_shell
    assert "React Native is not the preferred path" in native_shell
    assert "Go/No-Go Criteria" in native_shell
    assert "375x812" in design_system
    assert "412x915" in design_system
    assert "--mobile-hit-target" in design_system


def test_mobile_design_modules_do_not_introduce_runtime_components() -> None:
    for path in _DESIGN_DIR.glob("*.ts"):
        content = path.read_text(encoding="utf-8")
        assert "style={" not in content
        assert "React" not in content


def test_touch_primitives_foundation_contract_is_static_guarded() -> None:
    touch_button = (_PRIMITIVES_DIR / "TouchButton.tsx").read_text(encoding="utf-8")
    segmented = (_PRIMITIVES_DIR / "SegmentedControl.tsx").read_text(encoding="utf-8")
    exports = (_PRIMITIVES_DIR / "index.ts").read_text(encoding="utf-8")
    css = _read_css()
    docs = (Path(__file__).parent.parent / "docs" / "mobile-design-system.md").read_text(
        encoding="utf-8",
    )

    assert 'data-touch-primitive="TouchButton"' in touch_button
    assert "aria-pressed={pressed}" in touch_button
    assert 'type = "button"' in touch_button
    assert 'data-touch-primitive="SegmentedControl"' in segmented
    assert 'role="radiogroup"' in segmented
    assert 'role="radio"' in segmented
    assert "aria-checked={option.value === value}" in segmented
    assert "ArrowRight" in segmented and "ArrowLeft" in segmented
    assert 'export { TouchButton } from "./TouchButton";' in exports
    assert 'export { SegmentedControl } from "./SegmentedControl";' in exports
    assert ".touch-button" in css
    assert ".segmented-control" in css
    assert "min-height: var(--mobile-hit-target);" in css
    assert "TouchButton" in docs
    assert "SegmentedControl" in docs
    assert "SwipeRow" in docs and "PullToRefresh" in docs and "BottomSheet" in docs


def test_fleet_tab_has_mobile_runner_monitoring_cards() -> None:
    content = _read_index()

    for marker in [
        "fleet-mobile-runner-list",
        "mobile-runner-card",
        "mobile-runner-meter-row",
        "mobile-runner-meter-fill",
        "runner-fleet-desktop-list",
        "function machineTelemetryForRunner",
        "function runnerCurrentRun",
        "function compactRunnerActivity",
        "compactRunnerActivity(currentRun)",
        "dashboard live",
        "runners only",
    ]:
        assert marker in content

    assert "runnerCurrentRun(r, p.runs || [])" in content
    assert 'node.last_seen ? timeAgo(node.last_seen) : "not seen"' in content
    assert "new Date(node.last_seen).toLocaleString" not in content


def test_router_is_the_single_nav_source_of_truth() -> None:
    """main.tsx mounts React Router as the one nav source (issues #835, #831).

    The previous hand-rolled `window.location.pathname` + AppWithMobileShell nav
    has been retired: tabs are now real, deep-linkable routes. The old
    push-settings deep link redirects to the Notifications section of Settings
    (#1338), and the URL<->tab mapping lives in shell/routing.ts.
    """
    main_tsx = (_FRONTEND_DIR / "src" / "main.tsx").read_text(encoding="utf-8")

    assert _PUSH_SETTINGS.exists()
    for marker in [
        "BrowserRouter",
        "<Routes>",
        '<Route path="/t/:tabId"',
        "RoutedShell",
    ]:
        assert marker in main_tsx, f"missing router marker: {marker!r}"

    # The retired hand-rolled navigation must not reappear in the entry.
    assert "AppWithMobileShell" not in main_tsx
    assert "isPushSettingsRoute(window.location.pathname) ? <PushSettings />" not in main_tsx

    # The unmounted parallel router was retired in favour of the mounted one.
    assert not (_FRONTEND_DIR / "src" / "router.tsx").exists()

    # The URL<->tab mapping is the single source of truth for routing.
    routing_ts = (_FRONTEND_DIR / "src" / "shell" / "routing.ts").read_text(encoding="utf-8")
    for marker in ["pathnameToTabId", "tabIdToPath"]:
        assert marker in routing_ts, f"missing routing helper: {marker!r}"


def test_queue_desktop_route_bypasses_legacy_app() -> None:
    """The Queue desktop tab is self-owned and must not remount legacy/App.tsx.

    QueueTab already fetches `/api/queue` when rendered without legacy-owned
    props. Keep the modern desktop shell pointed at the extracted page so #949
    continues shrinking the legacy fallback surface instead of expanding it.
    """
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    queue_page = (_FRONTEND_DIR / "src" / "pages" / "Queue" / "index.tsx").read_text(
        encoding="utf-8",
    )

    assert 'case "queue":' in routed_shell
    assert "const LazyQueueTab = React.lazy(" in routed_shell
    assert "return <LazyQueueTab />;" in routed_shell
    assert 'import("../pages/Queue")' in routed_shell
    assert not re.search(r'^import\s[^;]*from\s+"\.\./pages/Queue"', routed_shell, re.M)
    assert 'fetch("/api/queue")' in queue_page
    assert "p.queue ?? localQueue ?? {}" in queue_page


def test_org_tab_is_retired_into_projects() -> None:
    """Organization folded into Projects, which shows per-repo CI from /api/repos (#1338)."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    projects_page = (_FRONTEND_DIR / "src" / "pages" / "ProjectsPage.tsx").read_text(
        encoding="utf-8",
    )

    assert not (_FRONTEND_DIR / "src" / "pages" / "Org.tsx").exists()
    assert 'case "org":' not in routed_shell
    assert 'legacyFetch("/api/repos"' in projects_page


def test_machines_desktop_route_bypasses_legacy_app() -> None:
    """The Machines desktop tab owns its data outside legacy/App.tsx (#949)."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    machines_page = (_FRONTEND_DIR / "src" / "pages" / "Machines.tsx").read_text(
        encoding="utf-8",
    )

    assert 'case "machines":' in routed_shell
    assert "const LazyMachinesPage = React.lazy(" in routed_shell
    assert "return <LazyMachinesPage />;" in routed_shell
    assert 'import("../pages/Machines")' in routed_shell
    assert not re.search(r'^import\s[^;]*from\s+"\.\./pages/Machines"', routed_shell, re.M)
    assert 'legacyFetch("/api/fleet/nodes"' in machines_page
    assert 'legacyFetch("/api/runners"' in machines_page
    assert "export function MachinesPage" in machines_page


def test_tests_desktop_route_bypasses_legacy_app() -> None:
    """The Tests view owns its data outside legacy/App.tsx (#949).

    Since #1338 it renders inside Operations → Diagnostics, and the old ``tests``
    route redirects there instead of routing to a top-level tab.
    """
    routing = (_FRONTEND_DIR / "src" / "shell" / "routing.ts").read_text(encoding="utf-8")
    subsection = (_FRONTEND_DIR / "src" / "pages" / "Operations" / "OperationsTestsSubsection.tsx").read_text(
        encoding="utf-8",
    )
    tests_page = (_FRONTEND_DIR / "src" / "pages" / "TestsPage.tsx").read_text(
        encoding="utf-8",
    )

    assert 'table["tests"] = TESTS_REDIRECT;' in routing
    assert "<TestsPage />" in subsection
    assert 'legacyFetch("/api/heavy-tests/repos"' in tests_page
    assert 'legacyFetch("/api/tests/ci-results"' in tests_page
    assert "export function TestsPage" in tests_page


def test_runner_schedule_desktop_route_bypasses_legacy_app() -> None:
    """The Runner Schedule desktop tab owns its data outside legacy/App.tsx (#949)."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    schedule_page = (_FRONTEND_DIR / "src" / "pages" / "RunnerSchedule.tsx").read_text(
        encoding="utf-8",
    )

    assert 'case "runner-schedule":' in routed_shell
    assert "const LazyRunnerSchedulePage = React.lazy(" in routed_shell
    assert "return <LazyRunnerSchedulePage />;" in routed_shell
    assert 'legacyFetch("/api/fleet/schedule"' in schedule_page
    assert 'method: "POST"' in schedule_page
    assert "export function RunnerSchedulePage" in schedule_page


def test_workflows_desktop_route_bypasses_legacy_app() -> None:
    """The Workflows desktop tab owns list/dispatch data outside legacy/App.tsx (#949)."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    workflows_page = (_FRONTEND_DIR / "src" / "pages" / "WorkflowsPage.tsx").read_text(
        encoding="utf-8",
    )

    assert 'case "workflows":' in routed_shell
    assert "const LazyWorkflowsPage = React.lazy(" in routed_shell
    assert "return <LazyWorkflowsPage />;" in routed_shell
    assert 'legacyFetch("/api/workflows/list"' in workflows_page
    assert 'legacyFetch("/api/workflows/dispatch"' in workflows_page
    assert "export function WorkflowsPage" in workflows_page


def test_assessments_tab_is_retired_into_projects() -> None:
    """Assessments split into Projects: score history plus an assessment.run request (#1338)."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    projects_page = (_FRONTEND_DIR / "src" / "pages" / "ProjectsPage.tsx").read_text(
        encoding="utf-8",
    )

    assert not (_FRONTEND_DIR / "src" / "pages" / "AssessmentsPage.tsx").exists()
    assert not (_FRONTEND_DIR / "src" / "pages" / "Assessments.tsx").exists()
    assert 'case "assessments":' not in routed_shell
    assert 'legacyFetch("/api/assessments/scores"' in projects_page
    assert 'kind: "assessment.run"' in projects_page


def test_credentials_settings_section_bypasses_legacy_app() -> None:
    """Credentials is a Settings section that owns probe data outside legacy/App.tsx (#949, #1338)."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    settings_page = (_FRONTEND_DIR / "src" / "pages" / "Settings" / "SettingsPage.tsx").read_text(
        encoding="utf-8",
    )
    credentials_page = (_FRONTEND_DIR / "src" / "pages" / "CredentialsPage.tsx").read_text(encoding="utf-8")

    assert 'case "settings":' in routed_shell
    assert "const LazySettingsPage = React.lazy(" in routed_shell
    assert "return <LazySettingsPage />;" in routed_shell
    assert "<CredentialsPage />" in settings_page
    assert "<CredentialsMobile />" in settings_page
    assert 'legacyFetch("/api/credentials"' in credentials_page
    assert 'legacyFetch("/api/credentials/set-key"' not in credentials_page
    assert "export function CredentialsPage" in credentials_page


def test_feature_requests_desktop_route_bypasses_legacy_app() -> None:
    """The Code Requests desktop tab owns request/template data outside legacy/App.tsx (CR-1, #1281)."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    code_requests_page = (_FRONTEND_DIR / "src" / "pages" / "CodeRequestsPage.tsx").read_text(encoding="utf-8")

    assert 'case "code-requests":' in routed_shell
    assert 'case "feature-requests":' in routed_shell
    assert "const LazyCodeRequestsPage = React.lazy(" in routed_shell
    assert "return <LazyCodeRequestsPage />;" in routed_shell
    assert 'legacyFetch("/api/repos"' in code_requests_page
    assert 'legacyFetch("/api/code-requests"' in code_requests_page
    assert 'legacyFetch("/api/code-requests/templates"' in code_requests_page
    assert "submitStaffRequest" in code_requests_page
    assert 'legacyFetch("/api/settings/prompt-notes"' in code_requests_page
    assert 'legacyFetch("/api/prompt-templates"' not in code_requests_page
    assert "export function CodeRequestsPage" in code_requests_page


def test_fleet_orchestration_desktop_route_bypasses_legacy_app() -> None:
    """The Fleet Orchestration desktop tab owns orchestration data outside legacy/App.tsx."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    orchestration_page = (_FRONTEND_DIR / "src" / "pages" / "FleetOrchestrationPage.tsx").read_text(encoding="utf-8")

    assert 'case "fleet-orchestration":' in routed_shell
    assert "const LazyFleetOrchestrationPage = React.lazy(" in routed_shell
    assert "return <LazyFleetOrchestrationPage />;" in routed_shell
    assert 'legacyFetch("/api/fleet/orchestration"' in orchestration_page
    assert 'legacyFetch("/api/fleet/orchestration/dispatch"' in orchestration_page
    assert 'legacyFetch("/api/fleet/orchestration/deploy"' in orchestration_page
    assert "export function FleetOrchestrationPage" in orchestration_page


def test_overview_desktop_route_bypasses_legacy_app() -> None:
    """The Overview desktop tab owns fleet data outside legacy/App.tsx."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    overview_page = (_FRONTEND_DIR / "src" / "pages" / "OverviewPage.tsx").read_text(encoding="utf-8")

    assert 'case "overview":' in routed_shell
    assert "const LazyOverviewPage = React.lazy(" in routed_shell
    assert "return <LazyOverviewPage />;" in routed_shell
    assert '"/api/stats"' in overview_page
    assert '"/api/runners"' in overview_page
    assert '"/api/fleet/nodes"' in overview_page
    assert 'legacyFetch("/api/fleet/control/" + action' in overview_page
    assert 'legacyFetch("/api/runners/" + id + "/" + action' in overview_page
    assert "export function OverviewPage" in overview_page
    # #2990: the page is a dynamic-import chunk, never a static entry import.
    assert 'import("../pages/OverviewPage")' in routed_shell
    assert not re.search(r'^import\s[^;]*from\s+"\.\./pages/OverviewPage"', routed_shell, re.M)


def test_remediation_desktop_route_bypasses_legacy_app() -> None:
    """The Remediation desktop tab owns remediation data outside legacy/App.tsx."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    remediation_page = (_FRONTEND_DIR / "src" / "pages" / "RemediationPage.tsx").read_text(encoding="utf-8")

    assert 'case "remediation":' in routed_shell
    assert "const LazyRemediationPage = React.lazy(" in routed_shell
    assert "return <LazyRemediationPage />;" in routed_shell
    assert 'getJson("/api/agent-remediation/config"' in remediation_page
    assert 'getJson("/api/agent-remediation/workflows"' in remediation_page
    assert 'getJson("/api/agent-remediation/history"' in remediation_page
    assert 'legacyFetch("/api/agent-remediation/config"' in remediation_page
    assert 'legacyFetch("/api/agent-remediation/plan"' in remediation_page
    assert "buildPrefilledRemediationUrl" in remediation_page
    assert "export function RemediationPage" in remediation_page
    # #2990: the page is a dynamic-import chunk, never a static entry import.
    assert 'import("../pages/RemediationPage")' in routed_shell
    assert not re.search(r'^import\s[^;]*from\s+"\.\./pages/RemediationPage"', routed_shell, re.M)


def test_native_mobile_tabs_do_not_build_legacy_fallback() -> None:
    """Mobile tabs render native pages; the fallback is the desktop page (#949, #1345)."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )
    mobile_shell = (_FRONTEND_DIR / "src" / "shell" / "MobileShell.tsx").read_text(
        encoding="utf-8",
    )

    for marker in [
        "overview: (",
        "<LazyFleetMobile />",
        "queue: (",
        "<LazyQueueMobile />",
        "remediation: (",
        "<LazyRemediationMobile",
        "reports: (",
        "<LazyReportsMobile />",
        "const mobileFallback = mobileTabContent[mobileTab] ? null :",
        "nativeDesktopTabContent(mobileTab, onThreadSelected)",
    ]:
        assert marker in routed_shell

    # #2990: mobile views are lazy chunks mapped to the native components,
    # and must not be statically imported into the entry bundle.
    for lazy_name, export in [
        ("LazyFleetMobile", "FleetMobile"),
        ("LazyReportsMobile", "ReportsMobile"),
        ("LazyRemediationMobile", "RemediationMobile"),
        ("LazyQueueMobile", "QueueMobile"),
    ]:
        assert f"const {lazy_name} = React.lazy(" in routed_shell
        assert re.search(rf"\{{\s*{export}\s*\}}\)\s*=>\s*\(\{{\s*default:\s*{export}", routed_shell)
        assert not re.search(rf"^import\s*\{{[^}}]*{export}[^}}]*\}}\s*from", routed_shell, re.M)

    assert "{mobileFallback}" in routed_shell
    assert "LegacyApp" not in routed_shell
    assert "children?: ReactNode" in mobile_shell
    assert "{nativeContent ?? children}" in mobile_shell
    assert "children: ReactNode" not in mobile_shell


def test_modern_desktop_shell_has_no_legacy_fallback() -> None:
    """Registered desktop tabs must route natively instead of falling back."""
    routed_shell = (_FRONTEND_DIR / "src" / "shell" / "RoutedShell.tsx").read_text(
        encoding="utf-8",
    )

    assert "chromeless" not in routed_shell
    assert "nativeContent ??" not in routed_shell
    assert "{nativeContent}" in routed_shell


def test_every_registered_desktop_tab_has_native_route_content() -> None:
    """Adding a nav tab must add native desktop content, not revive legacy fallback."""
    nav_registry = _NAV_REGISTRY.read_text(encoding="utf-8")
    nav_data = _SRC_DIR / "shell" / "navRegistryData.ts"
    if nav_data.exists():
        nav_registry += "\n" + nav_data.read_text(encoding="utf-8")
    routed_shell = _ROUTED_SHELL.read_text(encoding="utf-8")

    registered_tabs = set(re.findall(r'tabId:\s*"([^"]+)"', nav_registry))
    routed_tabs = set(
        re.findall(r'case\s+"([^"]+)":', routed_shell[routed_shell.index("function nativeDesktopTabContent") :])
    )

    assert registered_tabs
    assert registered_tabs <= routed_tabs


def test_runner_dashboard_audit_closeout_evidence_tracks_final_issues() -> None:
    """The #949/#951 closeout record must remain tied to the checked guards."""
    closeout = _AUDIT_CLOSEOUT.read_text(encoding="utf-8")

    assert "#949" in closeout
    assert "#951" in closeout
    assert "tests/test_frontend_integrity.py" in closeout
    assert "tests/api/test_router_dependency_contracts.py" in closeout


def test_main_tsx_has_root_suspense_fallback() -> None:
    main_tsx = (_FRONTEND_DIR / "src" / "main.tsx").read_text(encoding="utf-8")
    assert "<React.Suspense" in main_tsx
    assert 'role="status"' in main_tsx
    assert 'aria-label="Loading dashboard"' in main_tsx


# ---------------------------------------------------------------------------
# Single source of truth enforcement (issue #3)
# ---------------------------------------------------------------------------


def test_jsx_archive_removed() -> None:
    """RunnerDashboard.jsx must not exist — index.html is the sole canonical frontend.

    The JSX file was an unused reference copy that violated DRY. Removing it
    ensures feature logic lives in exactly one place.
    """
    jsx_path = _FRONTEND_DIR / "RunnerDashboard.jsx"
    assert not jsx_path.exists(), (
        "RunnerDashboard.jsx must not exist. "
        "frontend/index.html is the canonical frontend source. "
        "Do not re-introduce a second implementation."
    )


def test_index_html_is_only_frontend_source() -> None:
    """No other .jsx or .tsx files should exist in frontend/ at runtime."""
    unexpected = [p for p in _FRONTEND_DIR.iterdir() if p.suffix in {".jsx", ".tsx"} and p.is_file()]
    assert not unexpected, (
        f"Unexpected transpilable source files in frontend/: {[p.name for p in unexpected]}. "
        "frontend/index.html is the only runtime source — no build step exists."
    )
