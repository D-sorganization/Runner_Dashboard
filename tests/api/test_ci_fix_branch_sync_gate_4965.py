"""#4965: the fleet orchestrator must never sync draft PRs, and may only sync a ready
PR on a real conflict or a merge-queue eviction.

The branch-sync dispatch is the ``kind="merge_conflict"`` CI-fix (its prompt merges
``origin/<base>`` into the PR head). The webhook ``dequeued`` path proves both facts from
the event payload; the direct ``POST /api/remediation/ci-fix/dispatch`` seam the hub's
orchestrator calls carried no gate at all — it would sync a draft PR, or a ready PR that
is merely behind, which AGENTS.md forbids ("never update PR branches to keep up with main").
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import ci_fix_dispatch
import ci_fix_service
import pytest
from ci_fix_dispatch import CIFixLockManager
from fastapi.testclient import TestClient
from identity import Principal, require_principal

from backend.server import app

OPERATOR = Principal(id="op", type="human", name="Op", roles=["operator"], scopes=["remediation.dispatch"])

DISPATCH_PATH = "/api/remediation/ci-fix/dispatch"
PR_PATH = "/repos/D-sorganization/Runner_Dashboard/pulls/310"


class FakeLauncher:
    def __init__(self) -> None:
        self.commands: list[Any] = []

    async def __call__(self, cmd: Any, caller: Principal) -> dict[str, Any]:
        self.commands.append(cmd)
        return {"dry_run": False, "run": {"id": f"run-fake{len(self.commands)}", "status": "queued"}}


class FakeGitHub:
    """Stands in for ``gh_client.get``; any unexpected path raises (proves no hidden fetch)."""

    def __init__(self, responses: dict[str, Any], *, fail: bool = False) -> None:
        self.responses = responses
        self.fail = fail
        self.calls: list[str] = []

    async def get(self, path: str) -> Any:
        self.calls.append(path)
        if self.fail:
            raise RuntimeError("github down")
        for prefix, value in self.responses.items():
            if path.startswith(prefix):
                return value
        raise AssertionError(f"unexpected GitHub GET {path}")


@pytest.fixture
def launcher(monkeypatch: pytest.MonkeyPatch) -> FakeLauncher:
    fake = FakeLauncher()
    monkeypatch.setattr(ci_fix_service, "dispatch_staff_run", fake)
    monkeypatch.setattr(
        ci_fix_service, "available_providers", lambda: dict.fromkeys(("claude", "codex", "antigravity"), True)
    )
    monkeypatch.setattr(ci_fix_dispatch, "_agy_runs_unattended", lambda: False)
    return fake


@pytest.fixture
def locks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> CIFixLockManager:
    db = tmp_path / "ci_fix_locks.db"
    mgr = CIFixLockManager(path=db)
    monkeypatch.setattr(ci_fix_service, "GLOBAL_CI_FIX_LOCK_MGR", mgr)
    import ci_fix_attempt_store as attempt_mod
    from ci_fix_attempt_store import CIFixAttemptStore

    attempt_store = CIFixAttemptStore(db)
    monkeypatch.setattr(attempt_mod, "_GLOBAL_ATTEMPT_STORE", attempt_store)
    monkeypatch.setattr(ci_fix_service, "global_ci_fix_attempt_store", lambda: attempt_store)
    return mgr


@pytest.fixture
def audit_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "ci_fix_audit.json"
    monkeypatch.setattr(ci_fix_dispatch, "DEFAULT_AUDIT_PATH", path)
    return path


@pytest.fixture
def operator_client() -> Any:
    app.dependency_overrides[require_principal] = lambda: OPERATOR
    yield TestClient(app, headers={"X-Requested-With": "XMLHttpRequest"})
    app.dependency_overrides.pop(require_principal, None)


def _sync_body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "repo": "Runner_Dashboard",
        "pr_number": 310,
        "kind": "merge_conflict",
        "branch": "feat/sync-me",
    }
    body.update(over)
    return body


def _pr(draft: bool, mergeable_state: str) -> dict[str, Any]:
    return {
        "number": 310,
        "state": "open",
        "draft": draft,
        "mergeable_state": mergeable_state,
        "head": {"ref": "feat/sync-me"},
        "base": {"ref": "main"},
    }


# ─── pure admission gate ─────────────────────────────────────────────────────


def test_draft_pr_is_never_admitted_for_branch_sync() -> None:
    """#4965: a draft head refuses sync even with a live conflict."""
    reason = ci_fix_service.branch_sync_admission(draft=True, mergeable_state="dirty")
    assert "draft" in reason.lower()


@pytest.mark.parametrize("mergeable_state", ["clean", "behind", "blocked", "unknown", ""])
def test_ready_pr_without_conflict_is_not_admitted(mergeable_state: str) -> None:
    """ "Merely behind" must not churn the branch (AGENTS.md merge-queue rule)."""
    reason = ci_fix_service.branch_sync_admission(draft=False, mergeable_state=mergeable_state)
    assert reason
    assert "conflict" in reason.lower() or "eviction" in reason.lower()


def test_ready_conflicting_pr_is_admitted() -> None:
    assert ci_fix_service.branch_sync_admission(draft=False, mergeable_state="dirty") == ""


# ─── direct /dispatch seam (fleet orchestrator entry point) ──────────────────


def test_direct_sync_of_draft_pr_refused_409(
    operator_client: TestClient,
    launcher: FakeLauncher,
    locks: CIFixLockManager,
    audit_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ci_fix_service, "gh_client", FakeGitHub({PR_PATH: _pr(draft=True, mergeable_state="dirty")}))
    resp = operator_client.post(DISPATCH_PATH, json=_sync_body())
    assert resp.status_code == 409
    assert "draft" in resp.json()["detail"].lower()
    assert launcher.commands == []
    assert not locks.is_locked("Runner_Dashboard", 310)
    assert not audit_file.exists()


def test_direct_sync_of_ready_non_conflicting_pr_refused_409(
    operator_client: TestClient,
    launcher: FakeLauncher,
    locks: CIFixLockManager,
    audit_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ci_fix_service, "gh_client", FakeGitHub({PR_PATH: _pr(draft=False, mergeable_state="behind")}))
    resp = operator_client.post(DISPATCH_PATH, json=_sync_body())
    assert resp.status_code == 409
    assert launcher.commands == []
    assert not locks.is_locked("Runner_Dashboard", 310)


def test_direct_sync_of_ready_conflicting_pr_launches(
    operator_client: TestClient,
    launcher: FakeLauncher,
    locks: CIFixLockManager,
    audit_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ci_fix_service, "gh_client", FakeGitHub({PR_PATH: _pr(draft=False, mergeable_state="dirty")}))
    resp = operator_client.post(DISPATCH_PATH, json=_sync_body())
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "dispatched"
    assert len(launcher.commands) == 1
    assert "merge `origin/main` into" in launcher.commands[0].prompt.lower()


def test_direct_sync_gate_fails_closed_when_github_unreadable(
    operator_client: TestClient,
    launcher: FakeLauncher,
    locks: CIFixLockManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ci_fix_service, "gh_client", FakeGitHub({}, fail=True))
    resp = operator_client.post(DISPATCH_PATH, json=_sync_body())
    assert resp.status_code == 409
    assert launcher.commands == []
    assert not locks.is_locked("Runner_Dashboard", 310)


def test_queue_eviction_channel_skips_the_live_gate(
    operator_client: TestClient,
    launcher: FakeLauncher,
    locks: CIFixLockManager,
    audit_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A from-queue-eviction dispatch carries its conflict proof; no extra GitHub read (webhook flow)."""
    gh = FakeGitHub({})
    monkeypatch.setattr(ci_fix_service, "gh_client", gh)
    resp = operator_client.post(DISPATCH_PATH, json=_sync_body(from_queue=True))
    assert resp.status_code == 200, resp.text
    assert len(launcher.commands) == 1
    assert gh.calls == []


def test_ci_failure_dispatch_untouched_by_the_gate(
    operator_client: TestClient,
    launcher: FakeLauncher,
    locks: CIFixLockManager,
    audit_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate is branch-sync-only: a plain CI fix never triggers the PR-state fetch."""
    gh = FakeGitHub({})
    monkeypatch.setattr(ci_fix_service, "gh_client", gh)
    resp = operator_client.post(DISPATCH_PATH, json={"repo": "Runner_Dashboard", "pr_number": 310, "branch": "feat/x"})
    assert resp.status_code == 200, resp.text
    assert len(launcher.commands) == 1
    assert gh.calls == []
