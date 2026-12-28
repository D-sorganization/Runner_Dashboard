"""#5507: a token-bound non-Cursor run must re-verify its issue lease right before Popen.

``staff.lease.acquire`` persists the CAS epoch (``lease_token`` + ``lease_id``)
before prompt/env preparation, but the runner's last pre-launch check returned
early for every provider except Cursor. An epoch expiring or being replaced
during preparation let a stale run launch over the successor lane. These tests
drive the real ``StaffRunner._execute`` path with Popen mocked.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coordination import claim_state as claim_state_mod
from staff.adapters import ProviderAdapter
from staff.github_run_env import StaffGithubToken
from staff.plan import RunPlan
from staff.runner import StaffRunner
from staff.store import RunRecord, RunStore

from staff.roles import RoleSpec

pytestmark = pytest.mark.unit

REPO = "Runner_Dashboard"
ISSUE = 5507
AGENT = "claude"
SESSION = "staff-run-5507-prelaunch"

_FAKE_GHS = "ghs_" + "A" * 40 + "_jwtbody"
_FAKE_GITHUB_ENV = {"PATH": "/bin", "GH_TOKEN": _FAKE_GHS, "GITHUB_TOKEN": _FAKE_GHS}
_FAKE_GITHUB_CRED = StaffGithubToken(token=_FAKE_GHS, expires_at=0.0, source="github_app")

_ADAPTER = ProviderAdapter(provider_id="claude", label="Test Claude", executable="claude", argv=())


@pytest.fixture(autouse=True)
def _isolated_claim_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    claim_state_mod.reset_claim_state_store()
    try:
        yield
    finally:
        claim_state_mod.reset_claim_state_store()


def _setup(tmp_path: Path) -> tuple[StaffRunner, RunStore, RunRecord, RunPlan, Path]:
    store = RunStore(tmp_path / "runs.db")
    runner = StaffRunner(store=store, adapters={"claude": _ADAPTER})
    role = RoleSpec(
        name="maintenance",
        title="Maintenance",
        providers=("claude",),
        permissions={
            "lease": True,
            "push_branch": True,
            "open_pr": True,
            "merge": False,
            "host_shell": False,
            "notify_user": False,
        },
    )
    runner._roles_loader = lambda: {"maintenance": role}
    rec = RunRecord(
        id="run-5507-prelaunch",
        role="maintenance",
        provider="claude",
        model="default",
        machine="local",
        repo=REPO,
        target_kind="issue",
        target_ref=f"#{ISSUE}",
        prompt="test",
    )
    store.create_run(rec)
    plan = RunPlan(
        role="maintenance",
        provider="claude",
        model="default",
        repo=REPO,
        target_kind="issue",
        target_ref=f"#{ISSUE}",
        operator_prompt="",
        prompt="test",
        argv=[],
        branch="",
        lease_ritual=True,
        execution_mode="local",
    )
    workdir = tmp_path / "work"
    workdir.mkdir()
    return runner, store, rec, plan, workdir


def _mint() -> Any:
    cas = claim_state_mod.acquire_compare_and_set(REPO, ISSUE, agent=AGENT, session=SESSION, kind="issue")
    assert cas.acquired
    return cas


def _bind(store: RunStore, rec: RunRecord, token: object) -> None:
    store.update_run(rec.id, lease_id=SESSION, lease_token=token)


def _set_expiry(expires_at: float) -> None:
    claim_state_mod.get_store()._execute(
        "UPDATE issue_claims SET expires_at = ? WHERE kind = 'issue' AND issue = ?", (expires_at, ISSUE)
    )


def _execute(runner: StaffRunner, rec: RunRecord, plan: RunPlan, workdir: Path) -> MagicMock:
    def fake_popen(*args: Any, **kwargs: Any) -> Any:
        mock_proc = MagicMock()
        mock_proc.pid = 5507
        mock_proc.stdin = None
        mock_proc.stdout = iter(["STAFF_RESULT: ok\n"])
        mock_proc.wait.return_value = 0
        mock_proc.poll.return_value = 0
        return mock_proc

    with (
        patch(
            "staff.cloud_dispatch.resolve_execute_launch",
            return_value=(["claude"], "claude (local)", None),
        ),
        patch(
            "staff.runner_ops.prepare_staff_run_github_env",
            return_value=(_FAKE_GITHUB_ENV, _FAKE_GITHUB_CRED),
        ),
        patch("subprocess.Popen", side_effect=fake_popen) as mock_popen,
        patch("staff.runner.revoke_run_token") as revoke,
        patch("staff.runner.workspace.finalize_run_worktree") as finalize_worktree,
    ):
        runner._execute(rec, plan, workdir, lease_note="")
    # Normal cleanup path runs even when the pre-launch re-check blocks (#5507).
    revoke.assert_called_once_with(rec.id)
    finalize_worktree.assert_called_once()
    return mock_popen


def _assert_blocked(store: RunStore, rec: RunRecord, mock_popen: MagicMock) -> None:
    assert not mock_popen.called
    updated = store.get_run(rec.id)
    assert updated is not None
    assert updated.status == "blocked"
    assert updated.failure_class == "lease_blocked"


def test_expired_issue_lease_blocks_before_popen(tmp_path: Path) -> None:
    runner, store, rec, plan, workdir = _setup(tmp_path)
    cas = _mint()
    _bind(store, rec, cas.token)
    _set_expiry(1.0)  # epoch 1, deadline long past

    mock_popen = _execute(runner, rec, plan, workdir)

    _assert_blocked(store, rec, mock_popen)


def test_lease_at_exact_deadline_is_dead_and_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Expiry includes equality: ``now == expires_at`` is already lost (#4598 contract)."""
    runner, store, rec, plan, workdir = _setup(tmp_path)
    cas = _mint()
    _bind(store, rec, cas.token)
    deadline = 1_700_000_000.0
    _set_expiry(deadline)
    monkeypatch.setattr(time, "time", lambda: deadline)

    mock_popen = _execute(runner, rec, plan, workdir)

    _assert_blocked(store, rec, mock_popen)


def test_replacement_by_same_holder_with_new_token_blocks_and_is_untouched(tmp_path: Path) -> None:
    """Same agent+session but a newer epoch: the recorded token no longer matches."""
    runner, store, rec, plan, workdir = _setup(tmp_path)
    cas = _mint()
    _bind(store, rec, cas.token)
    claims = claim_state_mod.get_store()
    assert claims.release(REPO, ISSUE, agent=AGENT, session=SESSION, kind="issue", token=cas.token)
    fresh = _mint()
    assert fresh.token > cas.token

    mock_popen = _execute(runner, rec, plan, workdir)

    _assert_blocked(store, rec, mock_popen)
    row = claims.read(REPO, ISSUE, kind="issue")
    assert row is not None and row.token == fresh.token and row.agent == AGENT


def test_replacement_by_another_holder_blocks_and_is_untouched(tmp_path: Path) -> None:
    runner, store, rec, plan, workdir = _setup(tmp_path)
    cas = _mint()
    _bind(store, rec, cas.token)
    claims = claim_state_mod.get_store()
    assert claims.release(REPO, ISSUE, agent=AGENT, session=SESSION, kind="issue", token=cas.token)
    other = claim_state_mod.acquire_compare_and_set(REPO, ISSUE, agent="codex", session="codex-live", kind="issue")
    assert other.acquired

    mock_popen = _execute(runner, rec, plan, workdir)

    _assert_blocked(store, rec, mock_popen)
    row = claims.read(REPO, ISSUE, kind="issue")
    assert row is not None and row.token == other.token and row.agent == "codex"


def test_valid_tokened_lease_still_launches(tmp_path: Path) -> None:
    runner, store, rec, plan, workdir = _setup(tmp_path)
    cas = _mint()
    _bind(store, rec, cas.token)

    mock_popen = _execute(runner, rec, plan, workdir)

    assert mock_popen.called


def test_unbound_run_without_token_still_launches(tmp_path: Path) -> None:
    """No recorded token (legacy/unbound) preserves today's launch behaviour."""
    runner, store, rec, plan, workdir = _setup(tmp_path)

    mock_popen = _execute(runner, rec, plan, workdir)

    assert mock_popen.called


@pytest.mark.parametrize("forged_token", ["forged", 0, -1])
def test_malformed_recorded_token_blocks_before_popen(tmp_path: Path, forged_token: object) -> None:
    """DbC: str/non-positive tokens never coerce into a live epoch (#5301).

    Bool/float tokens are covered by ``validate_lease_token`` itself; the
    ``INTEGER`` column cannot round-trip them distinctly from ``1``.
    """
    runner, store, rec, plan, workdir = _setup(tmp_path)
    _mint()
    _bind(store, rec, forged_token)

    mock_popen = _execute(runner, rec, plan, workdir)

    _assert_blocked(store, rec, mock_popen)
