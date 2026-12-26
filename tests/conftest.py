# ---------------------------------------------------------------------------
# Fleet Testing Standards §5 — env vars MUST be set before heavy imports.
# See Repository_Management/docs/FLEET_TESTING_STANDARDS.md.
# ---------------------------------------------------------------------------
import os  # noqa: E402
import shlex  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402

if sys.platform == "win32" and "fcntl" not in sys.modules:
    import unittest.mock

    sys.modules["fcntl"] = unittest.mock.MagicMock()

# Backend singletons resolve their state directories during test collection.
# Give the whole process an isolated directory under the normal allowed config
# root before any backend import can read or mutate operator-owned state.
_test_config_root = Path.home() / ".config" / "runner-dashboard" / ".test-runs"
_test_config_root.mkdir(parents=True, exist_ok=True)
_test_config_dir = tempfile.TemporaryDirectory(prefix="pytest-", dir=_test_config_root, ignore_cleanup_errors=True)
os.environ["RUNNER_DASHBOARD_CONFIG_DIR"] = _test_config_dir.name
# CI-fix captures the audit directory at import. A late shadow writer falls
# back to that directory after per-test patches unwind (#5408).
os.environ["RUNNER_DASHBOARD_DATA_DIR"] = _test_config_dir.name
os.environ.pop("CI_FIX_SHADOW_BUCKET_DB", None)
# Starlette TestClient defaults to Host: testserver; httpx.AsyncClient's
# ASGITransport pattern used across this suite defaults to Host: test.
# Allow both only under pytest.
os.environ.setdefault("DASHBOARD_TRUSTED_EXTRA_HOSTS", "testserver,test")

# C-extension thread safety. Many "xdist worker crashed" failures
# come from MKL/OpenBLAS forking under xdist. Pin to single-threaded
# for tests; production code can re-thread itself if it needs to.
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

# Disable autoderiving fleet nodes in tests to prevent network timeouts
os.environ["AUTODERIVE_FLEET_NODES"] = "0"
os.environ["FLEET_NODES"] = ""
os.environ.setdefault("STAFF_MOCK_INSTALLED", "1")

# Strip git hook environment variables so tests creating temporary git repos are isolated
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
    os.environ.pop(_var, None)
os.environ["PRE_COMMIT_ALLOW_NO_CONFIG"] = "1"

# matplotlib headless backend, set before any matplotlib import.
os.environ.setdefault("MPLBACKEND", "Agg")

# Qt headless backend, for repos that import PyQt/PySide indirectly.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys  # noqa: E402

REPO_ROOT = Path(__file__).parent.parent.resolve()
_skills_dispatch = REPO_ROOT / "tests" / "fixtures" / "skills_dispatch"
if _skills_dispatch.is_dir():
    os.environ.setdefault("STAFF_SKILLS_DIR", str(_skills_dispatch))
backend_dir = str(REPO_ROOT / "backend")
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

repo_root_str = str(REPO_ROOT)
if repo_root_str not in sys.path:
    sys.path.insert(0, repo_root_str)

from tests.real_subprocess_popen import REAL_SUBPROCESS_POPEN  # noqa: E402

# #4393: on an operator host ``~/.config/runner-dashboard/machine_registry.yml``
# holds live topology, and the first test that imports ``server`` derived its
# role and hub URL from it. Point the "local operator config" slot at a missing
# file in this session's config dir before any other backend import, so the
# suite resolves the shipped stub exactly as CI does. Tests of the lookup order
# monkeypatch ``LOCAL_REGISTRY_PATH`` / ``MACHINE_REGISTRY_PATH`` themselves.
os.environ.pop("MACHINE_REGISTRY_PATH", None)
# #4393: ``deploy/fleet-gh/gh_app_credential.py`` copies ``~/.config/runner-dashboard/env``
# into ``os.environ`` when a test reaches its minter; on an operator host that leaked
# the node's real settings (``STAFF_REPOS_ROOT``, GitHub App config) into every later test.
os.environ["FLEET_GH_ENV_FILE"] = str(Path(_test_config_dir.name) / "fleet-gh-env")
try:
    import machine_registry as _machine_registry  # noqa: E402
except ImportError:  # backend not importable in some lanes
    pass
else:
    _machine_registry.LOCAL_REGISTRY_PATH = Path(_test_config_dir.name) / "machine_registry.yml"

# Fleet API clients (#1228) are stdlib scripts, imported by module name in tests/clients.
clients_dir = str(REPO_ROOT / "clients" / "fleet")
if clients_dir not in sys.path:
    sys.path.insert(0, clients_dir)

# Shared bash resolver (#1939): top-level tests import ``bash_host`` by module name.
deploy_tests_dir = str(REPO_ROOT / "tests" / "deploy")
if deploy_tests_dir not in sys.path:
    sys.path.insert(0, deploy_tests_dir)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_provider_cooldown_file(tmp_path, monkeypatch):
    """Keep durable staff provider cooldowns out of the real config dir."""
    monkeypatch.setenv("STAFF_PROVIDER_COOLDOWNS_FILE", str(tmp_path / "provider_cooldowns.json"))
    try:
        from staff import provider_cooldown
    except ImportError:  # backend not importable in some lanes
        yield
        return
    provider_cooldown.reload_provider_cooldowns()
    yield
    provider_cooldown.reload_provider_cooldowns()


@pytest.fixture(autouse=True)
def _isolated_dispatch_overlap_queue():
    """Prevent path-overlap dispatch sessions from leaking across tests (#4272)."""
    try:
        from dispatch_queue_link import reset_dispatch_queue_link_state
    except ImportError:
        yield
        return
    reset_dispatch_queue_link_state()
    yield
    reset_dispatch_queue_link_state()


@pytest.fixture(autouse=True)
def _no_real_provider_cli(monkeypatch):
    """Provider CLIs are never launched by tests; provider fixtures use fakes."""
    provider_names = {"codex", "claude", "agy", "antigravity"}

    def guarded_popen(args, *positional, **kwargs):
        command = args if isinstance(args, (list, tuple)) else shlex.split(os.fspath(args))
        if kwargs.get("shell"):
            shell_command = next(
                (command[index + 1] for index, token in enumerate(command[:-1]) if token == "-c"),
                None,
            )
            if shell_command is not None:
                command = shlex.split(os.fspath(shell_command))
        executable_index = 1 if command and os.path.basename(os.fspath(command[0])).lower() == "env" else 0
        executable = (
            os.path.basename(os.fspath(command[executable_index])).lower().removesuffix(".exe")
            if len(command) > executable_index
            else ""
        )
        if executable in provider_names:
            raise AssertionError(f"Tests must not execute a real provider CLI: {executable}")
        return REAL_SUBPROCESS_POPEN(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", guarded_popen)


def _inside_runner_work_tree(path: Path) -> bool:
    return "_work" in path.resolve().parts


def _work_tree_free_base() -> Path:
    """A writable scratch directory that is not inside any runner ``_work`` tree.

    Self-hosted runners point ``TMPDIR`` (and so pytest's ``tmp_path``) at
    ``<runner>/_work/_tmp``. The runner hooks treat everything below the first
    ``_work`` component as that runner's tree, so a fixture that models "a path
    outside a runner work tree", or lays out sibling runners of its own, cannot
    live under ``tmp_path`` there: the hook correctly resolves the *real*
    runner instead of the fixture's.
    """
    for candidate in (Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp")):  # noqa: S108
        if candidate.is_dir() and not _inside_runner_work_tree(candidate):
            return candidate
    raise RuntimeError("no writable scratch directory outside a runner _work tree is available")


@pytest.fixture
def outside_work_tree_path():
    """Per-test scratch directory guaranteed to sit outside any ``_work`` tree."""
    root = Path(tempfile.mkdtemp(prefix="rd-deploy-", dir=_work_tree_free_base())).resolve()
    assert not _inside_runner_work_tree(root), root
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(autouse=True)
def _hermetic_provider_login_state(monkeypatch, tmp_path_factory):
    """Keep the host user's real provider logins out of every test.

    Hosted runners have no ``~/.claude`` login, so credential probes see "not
    signed in". A self-hosted runner's user *is* signed in, and
    ``claude_oauth_session_alive`` then shells out to ``claude auth status``
    (which the no-real-provider-CLI guard rightly refuses) and could rewrite the
    operator's real credential files. Point the config roots at empty per-test
    directories and drop token env so results never depend on who runs the suite.
    Tests that exercise a login pin their own ``CLAUDE_CONFIG_DIR``/
    ``ANTIGRAVITY_HOME`` after this fixture runs.
    """
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude-config")))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path_factory.mktemp("antigravity-home")))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def _hermetic_provider_cli_discovery(monkeypatch):
    """Keep host-installed provider CLIs out of staff discovery (#2501).

    ``cli_version`` and ``ProviderAdapter.installed`` resolve executables with
    the shared ``shutil.which``; on a host with a real ``claude`` on PATH the
    probe path runs. Provider CLI names resolve to ``None`` unless a test pins
    ``shutil.which`` itself (or uses ``staff_cli_installed``); every other
    command resolves normally.
    """
    real_which = shutil.which
    provider_cli_names = {"codex", "claude", "agy", "antigravity"}

    def which(cmd, *args, **kwargs):
        if os.path.basename(os.fspath(cmd)).lower().removesuffix(".exe") in provider_cli_names:
            return None
        return real_which(cmd, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", which)


# ---------------------------------------------------------------------------
# Fleet Testing Standards §5 — block real outbound HTTP in the unit lane.
# This dashboard backend uses httpx + requests heavily; unit tests must mock.
# Tests that genuinely need network must be marked `requires_network` (or
# `integration` / `network`, which are already excluded from the default lane).
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _no_real_network_in_unit_lane(request, monkeypatch):
    """Block real outbound HTTP from unit tests by default."""
    if "unit" not in request.keywords:
        return
    if any(m in request.keywords for m in ("requires_network", "network", "integration", "e2e")):
        return

    def _refuse(*_a, **_kw):
        raise RuntimeError(
            "Unit test made a real network call. Mock with `respx` or "
            "`pytest-httpx`, or mark the test "
            "`@pytest.mark.requires_network`."
        )

    for module in ("httpx", "requests", "urllib.request"):
        try:
            mod = __import__(module, fromlist=["*"])
            for attr in ("get", "post", "put", "delete", "request"):
                if hasattr(mod, attr):
                    monkeypatch.setattr(mod, attr, _refuse, raising=False)
        except ImportError:
            pass


# Every GitHub credential source the backend can use (#1528): the httpx client
# reads the token and GitHub App env, and the ``gh`` CLI fallback reads its login
# from ``GH_CONFIG_DIR``.
_GITHUB_CREDENTIAL_ENV = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_APP_ID",
    "GITHUB_APP_INSTALLATION_ID",
    "GITHUB_APP_PRIVATE_KEY",
    "GITHUB_APP_PRIVATE_KEY_FILE",
)


@pytest.fixture(scope="session")
def _failing_gh_stub_dir(tmp_path_factory):
    """A directory holding a ``gh`` that always fails without touching the network (#4393)."""
    stub_dir = tmp_path_factory.mktemp("gh-stub")
    posix_stub = stub_dir / "gh"
    posix_stub.write_text("#!/bin/sh\necho 'gh is stubbed out in tests (#4393)' >&2\nexit 1\n", encoding="utf-8")
    posix_stub.chmod(0o755)
    (stub_dir / "gh.cmd").write_text(
        "@echo off\r\necho gh is stubbed out in tests (#4393) 1>&2\r\nexit /b 1\r\n", encoding="utf-8", newline=""
    )
    return stub_dir


@pytest.fixture(autouse=True)
def _no_real_github_credentials(tmp_path, monkeypatch, _failing_gh_stub_dir):
    """Tests never hold a real GitHub credential (#1528).

    With a developer's token or ``gh auth`` login visible, code-request tests
    created real issues via ``gh_utils.gh_api_write``. Every credential env var is
    removed, the ``gh`` CLI gets an empty per-test config dir, and ``gh_client``'s
    cached token is cleared. A test that needs a token sets a fake one itself.

    #4393: scrubbing env is not enough where ``gh`` is a wrapper that
    authenticates by itself (the fleet App wrapper): the ``gh api`` fallbacks in
    ``gh_utils`` and ``staff.claim_guard`` then read live issues and PRs. A
    failing stub goes first on PATH; a test's own fake ``gh`` is prepended
    later, so it still wins.
    """
    monkeypatch.setenv("PATH", os.pathsep.join([str(_failing_gh_stub_dir), os.environ.get("PATH", "")]))
    try:
        import gh_client  # noqa: PLC0415
    except ImportError:
        gh_client = None  # noqa: N816

    for name in _GITHUB_CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    gh_config = tmp_path / "gh-config"
    gh_config.mkdir(exist_ok=True)
    monkeypatch.setenv("GH_CONFIG_DIR", str(gh_config))
    if gh_client is not None:
        monkeypatch.setattr(gh_client, "_cached_token", None)
        monkeypatch.setattr(gh_client, "_cached_token_expires_at", 0.0)


@pytest.fixture(autouse=True)
def _isolate_ci_fix_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Synthetic dispatches must never count toward the operator's canary sample gate (#5408)."""
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(tmp_path / "ci_fix_shadow_buckets.db"))
    # The audit path is captured at import. Tests use both import names.
    for name in ("ci_fix_dispatch", "backend.ci_fix_dispatch"):
        dispatch = sys.modules.get(name)
        if dispatch is not None:
            monkeypatch.setattr(dispatch, "DEFAULT_AUDIT_PATH", tmp_path / "ci_fix_audit.json")


@pytest.fixture(autouse=True)
def _no_real_plan_quota(tmp_path, monkeypatch):
    """Quota gates read an empty per-test store, never the node's real plan windows (#1588)."""
    monkeypatch.setenv("STAFF_QUOTA_STATE", str(tmp_path / "staff_quota.json"))
    monkeypatch.setenv("STAFF_CODEX_SESSION_DIRS", str(tmp_path / "no-codex-sessions"))
    monkeypatch.delenv("STAFF_QUOTA_CEILING_PERCENT", raising=False)


@pytest.fixture(autouse=True)
def _isolate_host_metric_history(tmp_path, monkeypatch):
    """Fleet collections record host history (#5220); keep it out of the node's real state dir."""
    import host_metric_history  # noqa: PLC0415

    history = host_metric_history.HostMetricHistory(tmp_path / "host_metric_history.json", window_s=3600, interval_s=60)
    monkeypatch.setattr(host_metric_history, "get_history", lambda: history)


@pytest.fixture(autouse=True)
def _isolate_isa18_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ISA18_STATE_DIR", str(tmp_path / "isa18"))


@pytest.fixture(autouse=True)
def _no_real_barb_turnover_store(tmp_path, monkeypatch):
    """Panel completion appends a Barb turnover note (#2511); tests write it to a per-test store, never ``state/``."""
    from staff import barb_continuity  # noqa: PLC0415

    monkeypatch.setenv("BARB_CONTINUITY_DB", str(tmp_path / "barb_continuity.sqlite3"))
    monkeypatch.setattr(barb_continuity, "_DEFAULT_STORE", None)


@pytest.fixture(autouse=True)
def _no_real_chat_scratch_sweep(monkeypatch):
    """Chat turns never sweep the node's real temp dir or Claude projects root (#1688).

    Tests of the sweep itself reset ``_last_sweep`` explicitly.
    """
    import math  # noqa: PLC0415

    from staff import chat_scratch  # noqa: PLC0415

    monkeypatch.setattr(chat_scratch, "_last_sweep", math.inf)


@pytest.fixture(autouse=True)
def _reset_main_cache_between_tests():
    """Clear the shared backend cache before and after every test."""
    from cache_utils import cache_clear  # noqa: PLC0415

    cache_clear()
    yield
    cache_clear()


_HOST_DEVELOPMENT_AUTH_FLAGS = (
    "DASHBOARD_DEV_LOGIN",
    "DASHBOARD_LOOPBACK_AUTH",
    "DASHBOARD_LOOPBACK_OPERATOR_WRITES",
)


@pytest.fixture(autouse=True)
def _no_hub_proxy(monkeypatch):
    """Never forward a test's request to a live hub.

    On a fleet node the developer environment has ``MACHINE_ROLE=node`` and
    ``HUB_URL``; ``proxy_utils`` and ``server`` bind them at import, so fleet
    endpoints proxied to the real hub and returned live data. Every proxy path
    requires ``HUB_URL``, so clearing it is enough. Tests of the proxy itself
    set ``HUB_URL`` with ``patch.object``, which overrides this default.

    Self-hosted runners also export ``HUB_FLEET_TOKEN`` and loopback OAuth
    flags; those must not leak into the default test lane (#3000).
    """
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.delenv("HUB_URL", raising=False)
    for name in _HOST_DEVELOPMENT_AUTH_FLAGS:
        monkeypatch.delenv(name, raising=False)

    try:
        import dashboard_config  # noqa: PLC0415
    except ImportError:
        return

    monkeypatch.setattr(dashboard_config, "HUB_URL", None)
    try:
        import staff.github_run_env as github_run_env  # noqa: PLC0415
    except ImportError:
        github_run_env = None
    else:
        monkeypatch.setattr(github_run_env, "HUB_URL", None)

    server = sys.modules.get("server")  # heavy: patch only when a test loaded it
    if server is not None and hasattr(server, "HUB_URL"):
        monkeypatch.setattr(server, "HUB_URL", None)


def _make_principal(principal_id: str, role: str):
    """Factory: build a Principal with a single role for use in tests."""
    from identity import Principal  # noqa: PLC0415

    return Principal(id=principal_id, type="bot", name=f"Test {role.capitalize()}", roles=[role])


def make_principal(role: str, principal_id: str | None = None):
    """Public factory consumed by parametrised tests.

    Usage::

        @pytest.mark.parametrize("role", ["admin", "operator", "viewer"])
        def test_xxx(role):
            p = make_principal(role)
            ...
    """
    pid = principal_id or f"test-{role}"
    return _make_principal(pid, role)


@pytest.fixture
def admin_principal():
    """Pre-built admin Principal for opt-in use in tests."""
    return _make_principal("test-admin", "admin")


@pytest.fixture
def staff_cli_installed(monkeypatch):
    """Mark only named provider CLIs as present for provider-selection tests.

    Dispatch planning checks the real executable path. Tests that exercise policy
    rather than host installation use this opt-in fixture so CI does not depend on
    which agent CLIs happen to be on its PATH.
    """
    from staff.adapters import ProviderAdapter  # noqa: PLC0415

    from staff import cli_version

    installed_providers: set[str] = set()

    def _installed(adapter):  # noqa: ANN001
        return adapter.provider_id in installed_providers

    monkeypatch.setattr(ProviderAdapter, "installed", _installed)
    monkeypatch.setattr(cli_version, "is_outdated", lambda *a, **kw: False)
    monkeypatch.setattr(cli_version, "installed_version", lambda *a, **kw: (2, 0, 0))

    def _mark_installed(*providers: str) -> None:
        installed_providers.update(providers)

    return _mark_installed


@pytest.fixture
def operator_principal():
    """Pre-built operator Principal for opt-in use in tests."""
    return _make_principal("test-operator", "operator")


@pytest.fixture
def viewer_principal():
    """Pre-built viewer Principal for opt-in use in tests."""
    return _make_principal("test-viewer", "viewer")


@pytest.fixture
def make_authed_client():
    """Factory returning a FastAPI TestClient with the given Principal injected.

    Usage::

        def test_xxx(make_authed_client, admin_principal):
            client = make_authed_client(admin_principal)
            resp = client.get("/api/some-route")
            assert resp.status_code == 200
    """
    from fastapi.testclient import TestClient  # noqa: PLC0415
    from identity import require_principal  # noqa: PLC0415
    from server import app  # noqa: PLC0415

    def _make(principal):
        app.dependency_overrides[require_principal] = lambda: principal
        return TestClient(app, raise_server_exceptions=False)

    yield _make
    app.dependency_overrides.clear()


@pytest.fixture
def mock_auth():
    """Opt-in fixture: override require_principal with a permanent admin Principal.

    Tests that want the old "bypass auth" behaviour must declare this fixture
    explicitly.  It is **not** autouse — authorization is exercised by default.
    """
    from identity import Principal, require_principal  # noqa: PLC0415
    from server import app  # noqa: PLC0415

    def _mock_principal():
        return Principal(id="test-admin", type="bot", name="Test Admin", roles=["admin"])

    app.dependency_overrides[require_principal] = _mock_principal
    yield
    app.dependency_overrides.clear()


@pytest.fixture(scope="session", autouse=True)
def _session_staff_workspace(tmp_path_factory):
    """Keep leaked workers away from operator checkouts between tests (#2925)."""
    from staff import knowledge_refresh, workspace  # noqa: PLC0415

    root = tmp_path_factory.mktemp("staff-session")

    def configured_roots_only() -> list[Path]:
        configured = os.environ.get("STAFF_REPOS_ROOT", "")
        return [Path(p) for p in configured.split(os.pathsep) if p and Path(p).is_dir()]

    def no_clone(*_args, **_kwargs):
        raise AssertionError("clone_repo() is disabled in tests; provide a fake checkout")

    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("STAFF_REPOS_ROOT", raising=False)
        patch.setenv("STAFF_WORKTREES_ROOT", str(root / "worktrees"))
        patch.setenv("STAFF_RM_ROOT", str(root / "rm"))
        patch.setattr(workspace, "repos_roots", configured_roots_only)
        patch.setattr(knowledge_refresh, "repos_roots", configured_roots_only)
        patch.setattr(workspace, "clone_repo", no_clone)
        yield


@pytest.fixture(autouse=True)
def _hermetic_staff_workspace(tmp_path, monkeypatch, _session_staff_workspace):
    """Isolate staff.workspace so tests never touch a real checkout (#1521).

    ``staff.workspace.repos_roots()`` used to always append the developer's
    real ``~/Repositories`` (and friends) after any configured
    ``STAFF_REPOS_ROOT``, so a staff test that submitted a run could
    discover a real checkout and run real ``git worktree add`` / ``gh``
    against it. This fixture neutralizes discovery for every test: only a
    test's own ``STAFF_REPOS_ROOT`` is resolved, never the defaults, and
    worktree/RM-root paths live under this test's own ``tmp_path``.

    A test that genuinely needs a checkout must build a fake one under
    ``tmp_path`` and monkeypatch the relevant ``staff.workspace`` function
    itself (several already do this, e.g. ``find_repo_checkout`` /
    ``add_worktree`` in ``tests/api/test_staff_consolidation.py``) — that
    per-test monkeypatch simply overrides the default set up here.
    """
    # An operator STAFF_REPOS_ROOT would make repos_roots() return real checkouts;
    # a test that needs a corpus sets its own with monkeypatch.setenv.
    monkeypatch.delenv("STAFF_REPOS_ROOT", raising=False)

    from staff import workspace as workspace_mod  # noqa: PLC0415

    monkeypatch.setenv("STAFF_WORKTREES_ROOT", str(tmp_path / "staff-worktrees"))
    monkeypatch.setenv("STAFF_RM_ROOT", str(tmp_path / "staff-rm-root"))

    real_add_worktree = workspace_mod.add_worktree

    def _guarded_add_worktree(checkout, worktree, branch, **kwargs):
        # DbC guard: fail loudly instead of silently shelling out to real
        # git if a test-created run ever resolves a worktree path outside
        # this test's own tmp_path.
        try:
            Path(worktree).resolve().relative_to(tmp_path.resolve())
        except ValueError:
            raise AssertionError(
                f"add_worktree() target {worktree!r} is outside the pytest tmp_path "
                f"{tmp_path!r}; staff tests must never create real git worktrees (#1521)."
            ) from None
        return real_add_worktree(checkout, worktree, branch, **kwargs)

    monkeypatch.setattr(workspace_mod, "add_worktree", _guarded_add_worktree)


@pytest.fixture(autouse=True)
def _join_staff_runner_threads_after_test():
    """Join any outstanding ``StaffRunner`` worker threads after every test (#3778).

    Only ~a third of the call sites that dispatch through the ``get_runner()``
    singleton remember to call ``reset_runner()`` themselves. Doing it here,
    autouse and function-scoped, guarantees every test's daemon worker threads
    finish before the next test's fixtures touch shared/global state (store
    singleton, config dir), closing the race that produced nondeterministic
    nightly failures (``sqlite3.ProgrammingError: Cannot operate on a closed
    database``, stale active-run conflicts, stale status transitions).
    """
    yield
    from staff.runner_registry import reset_runner  # noqa: PLC0415

    reset_runner()


@pytest.fixture(scope="session", autouse=True)
def _cleanup_stores_session_teardown():
    yield
    try:
        from staff.store import reset_store  # noqa: PLC0415

        reset_store()
    except Exception:
        pass
    try:
        from staff.audit import reset_audit_store  # noqa: PLC0415

        reset_audit_store()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _staff_verification_off(monkeypatch):
    """Finished test runs never ask GitHub for their PR (#1516); verification tests opt in."""
    monkeypatch.setenv("STAFF_VERIFY_MODE", "off")


@pytest.fixture(autouse=True)
def _staff_oauth_preflight_ok(monkeypatch, request):  # noqa: ANN001
    """Stub OAuth preflight unless a module exercises the real probe (#2170)."""
    path = str(request.node.fspath or "")
    if (
        "test_staff_cli_oauth_session" in path
        or "test_staff_dispatch_provider_auth" in path
        or "test_staff_provider_auth_failover" in path
        or "test_architecture_map_contract" in path
    ):
        return

    def alive(*_args, **_kwargs):
        return True, ""

    for target in (
        "staff.cli_oauth_session.provider_oauth_session_alive",
        "staff.provider_dispatch_preflight.provider_oauth_session_alive",
        "staff.provider_auth_preflight.provider_oauth_session_alive",
        # Runs ``agy`` itself when the host has it on PATH (#2501).
        "staff.cli_oauth_session.antigravity_oauth_session_alive",
    ):
        monkeypatch.setattr(target, alive)
    # The host's real token expiry / refresh state must not reach the probe (#2501):
    # a logged-in dev machine otherwise yields synthetic ``provider-auth-*`` attention items.
    monkeypatch.setattr("staff.provider_auth_preflight.oauth_expiry_epoch_for_provider", lambda *_a, **_k: None)
    monkeypatch.setattr("staff.provider_auth_preflight.oauth_last_refresh_epoch_for_provider", lambda *_a, **_k: None)
    monkeypatch.setattr("staff.provider_auth_preflight.oauth_has_refresh_token_for_provider", lambda *_a, **_k: False)
    try:
        from staff.provider_auth_preflight import _cache  # noqa: PLC0415

        _cache.clear()
        _cache.update({"checked_at": None, "providers": {}, "machine": ""})
    except Exception:
        pass


def _staff_run_test_path(path: str) -> bool:
    """True when the test module may execute ``StaffRunner._execute`` (#2038)."""
    if "test_staff_github_run_env.py" in path:
        return False
    markers = (
        "/test_staff",
        "\\test_staff",
        "/staff/test_",
        "tests/staff/",
    )
    return any(m in path for m in markers)


@pytest.fixture(autouse=True)
def _stub_staff_github_run_env(monkeypatch, request):  # noqa: ANN001
    """Staff runs mint a real GitHub App token in production; staff tests stub it (#2038)."""
    path = str(request.node.fspath or "")
    if not _staff_run_test_path(path):
        return
    from staff.github_run_env import StaffGithubToken, build_staff_run_env  # noqa: PLC0415

    token = "ghs_" + "F" * 40 + "_teststub"

    def _prep(base_env, role, repo, **kwargs):  # noqa: ANN001
        env = build_staff_run_env(
            base_env,
            token,
            run_id=kwargs.get("run_id", "run-test-stub"),
            real_gh_path=kwargs.get("real_gh_path", "/usr/bin/gh"),
        )
        return env, StaffGithubToken(token=token, expires_at=0.0, source="test")

    monkeypatch.setattr("staff.runner_ops.prepare_staff_run_github_env", _prep)


def _live_staff_run_threads() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name.startswith("staff-run-") and t.is_alive()}


@pytest.fixture
def staff_launches(monkeypatch):
    """Record ``StaffRunner.launch`` instead of starting a real worker (#1863).

    A real ``staff-run-*`` worker outlives the test that submitted it, then
    prepares a worktree (or runs ``gh repo clone``) during a later test or
    between tests, and crashes on that test's closed run store. Yields the
    launched run ids; fails the test if a staff-run worker it started is alive.
    """
    from staff.runner import StaffRunner  # noqa: PLC0415

    launched: list[str] = []
    monkeypatch.setattr(StaffRunner, "launch", lambda _self, rec, _plan: launched.append(rec.id))
    already_running = _live_staff_run_threads()
    yield launched
    leaked = _live_staff_run_threads() - already_running
    assert not leaked, f"test started a real staff-run worker: {sorted(t.name for t in leaked)}"


@pytest.fixture
def mock_registry_hub_as_example(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve OAuth's registry-derived hub origin against the public example
    registry instead of the (now-empty) shipped ``machine_registry.yml``.

    #3082 category 1 stopped shipping real fleet topology in git. Tests that
    exercise "the registry's hub is the production OAuth origin" must supply
    their own registry data rather than depend on real values that no longer
    ship; ``backend/machine_registry.example.yml`` already documents a stable
    placeholder hub (``hub-a.fleet-example.ts.net``) for exactly this purpose.
    """
    import oauth_config  # noqa: PLC0415
    from security import safe_yaml_load  # noqa: PLC0415

    example_path = REPO_ROOT / "backend" / "machine_registry.example.yml"
    example_registry = safe_yaml_load(example_path)
    monkeypatch.setattr(
        oauth_config,
        "load_machine_registry",
        lambda *_a, **_k: example_registry,
    )
