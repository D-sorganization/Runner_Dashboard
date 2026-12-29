"""Runner integration for the Cursor dispatch pre-launch lease re-check (#3931 S2)."""

from __future__ import annotations

import dataclasses
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coordination import claim_state as claim_state_mod
from path_lease_store import PathLeaseStore
from staff.adapters import ProviderAdapter
from staff.github_run_env import StaffGithubToken
from staff.plan import RunPlan
from staff.runner import RunRecord, StaffRunner
from staff.store import RunStore

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_claim_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Cursor dispatch shares claim_state (#5278); give every test a fresh CAS table."""
    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    claim_state_mod.reset_claim_state_store()
    try:
        yield
    finally:
        claim_state_mod.reset_claim_state_store()


_FAKE_GHS = "ghs_" + "A" * 40 + "_jwtbody"
_FAKE_GITHUB_ENV = {"PATH": "/bin", "GH_TOKEN": _FAKE_GHS, "GITHUB_TOKEN": _FAKE_GHS}
_FAKE_GITHUB_CRED = StaffGithubToken(token=_FAKE_GHS, expires_at=0.0, source="github_app")


_CURSOR_ADAPTER = ProviderAdapter(
    provider_id="cursor-agent", label="Test Cursor", executable="cursor-agent", argv=(), installed_override=lambda: True
)


def _cursor_plan() -> RunPlan:
    return RunPlan(
        role="maintenance",
        provider="cursor-agent",
        model="default",
        repo="D-sorganization/Runner_Dashboard",
        target_kind="issue",
        target_ref="#101",
        operator_prompt="",
        prompt="test",
        argv=[],
        branch="",
        lease_ritual=False,
        execution_mode="cloud",
    )


def _runner(tmp_path: Path) -> tuple[StaffRunner, RunStore, RunRecord]:
    store = RunStore(tmp_path / "runs.db")
    runner = StaffRunner(store=store, adapters={"cursor-agent": _CURSOR_ADAPTER})
    from staff.roles import RoleSpec

    role = RoleSpec(
        name="maintenance",
        title="Maintenance",
        providers=("cursor-agent",),
        permissions={
            "lease": False,
            "push_branch": True,
            "open_pr": True,
            "merge": False,
            "host_shell": False,
            "notify_user": False,
        },
    )
    runner._roles_loader = lambda: {"maintenance": role}
    rec = RunRecord(
        id="run-cursor-lease-test",
        role="maintenance",
        provider="cursor-agent",
        model="default",
        machine="local",
        repo="D-sorganization/Runner_Dashboard",
        target_kind="issue",
        target_ref="#101",
        prompt="test",
    )
    store.create_run(rec)
    return runner, store, rec


def test_pre_launch_block_prevents_popen_when_another_run_holds_the_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    runner, store, rec = _runner(tmp_path)
    plan = _cursor_plan()
    workdir = tmp_path / "work"
    workdir.mkdir()

    from coordination.cursor_dispatch_lease import pre_launch_lease_recheck

    held = pre_launch_lease_recheck("D-sorganization/Runner_Dashboard", 101, None, "another-run", 3600.0)
    assert held is not None

    with (
        patch(
            "staff.cloud_dispatch.resolve_execute_launch",
            return_value=(["cursor-agent"], "cursor-agent (cloud)", None),
        ),
        patch(
            "staff.runner_ops.prepare_staff_run_github_env",
            return_value=(_FAKE_GITHUB_ENV, _FAKE_GITHUB_CRED),
        ),
        patch("subprocess.Popen") as mock_popen,
        patch("staff.runner.revoke_run_token") as revoke,
        patch("staff.runner.workspace.finalize_run_worktree") as finalize_worktree,
    ):
        runner._execute(rec, plan, workdir, lease_note="")
    assert not mock_popen.called
    revoke.assert_called_once_with(rec.id)
    finalize_worktree.assert_called_once()

    updated = store.get_run(rec.id)
    assert updated is not None
    assert updated.status == "blocked"
    assert updated.failure_class == "cursor_path_lease_blocked"


def test_pre_launch_passes_through_and_releases_lease_after_publish_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    runner, store, rec = _runner(tmp_path)
    plan = _cursor_plan()
    workdir = tmp_path / "work"
    workdir.mkdir()

    from path_lease_store import PathLeaseStore, default_path_lease_db_path

    def capture_call(*args: Any, **kwargs: Any) -> Any:
        mock_proc = MagicMock()
        mock_proc.pid = 4242
        mock_proc.stdin = None
        mock_proc.stdout = iter(["STAFF_RESULT: ok\n"])
        mock_proc.wait.return_value = 0
        mock_proc.poll.return_value = 0
        return mock_proc

    with (
        patch(
            "staff.cloud_dispatch.resolve_execute_launch",
            return_value=(["cursor-agent"], "cursor-agent (cloud)", None),
        ),
        patch(
            "staff.runner_ops.prepare_staff_run_github_env",
            return_value=(_FAKE_GITHUB_ENV, _FAKE_GITHUB_CRED),
        ),
        patch("subprocess.Popen", side_effect=capture_call),
        patch("staff.cloud_dispatch.record_cloud_session_from_transcript"),
    ):
        runner._execute(rec, plan, workdir, lease_note="")

    store2 = PathLeaseStore(default_path_lease_db_path())
    assert store2.check("D-sorganization/Runner_Dashboard", "issue:101") is None


def test_local_cursor_pr_run_releases_shared_claim_state_epoch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blocking 1: local cursor-agent runs on PR targets must release their claim_state epoch."""
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    store = RunStore(tmp_path / "runs.db")
    runner = StaffRunner(store=store, adapters={"cursor-agent": _CURSOR_ADAPTER})
    from staff.roles import RoleSpec

    role = RoleSpec(
        name="maintenance",
        title="Maintenance",
        providers=("cursor-agent",),
        permissions={
            "lease": False,
            "push_branch": True,
            "open_pr": True,
            "merge": False,
            "host_shell": False,
            "notify_user": False,
        },
    )
    runner._roles_loader = lambda: {"maintenance": role}
    rec = RunRecord(
        id="run-cursor-local-pr",
        role="maintenance",
        provider="cursor-agent",
        model="default",
        machine="local",
        repo="D-sorganization/Runner_Dashboard",
        target_kind="pr",
        target_ref="#202",
        prompt="test",
    )
    store.create_run(rec)
    plan = RunPlan(
        role="maintenance",
        provider="cursor-agent",
        model="default",
        repo="D-sorganization/Runner_Dashboard",
        target_kind="pr",
        target_ref="#202",
        operator_prompt="",
        prompt="test",
        argv=[],
        branch="",
        lease_ritual=False,
        execution_mode="local",
    )
    workdir = tmp_path / "work"
    workdir.mkdir()

    def fake_popen(*args: Any, **kwargs: Any) -> Any:
        mock_proc = MagicMock()
        mock_proc.pid = 4243
        mock_proc.stdin = None
        mock_proc.stdout = iter(["STAFF_RESULT: ok\n"])
        mock_proc.wait.return_value = 0
        mock_proc.poll.return_value = 0
        return mock_proc

    with (
        patch(
            "staff.cloud_dispatch.resolve_execute_launch",
            return_value=(["cursor-agent"], "cursor-agent (local)", None),
        ),
        patch("staff.runner_ops.prepare_staff_run_github_env", return_value=(_FAKE_GITHUB_ENV, _FAKE_GITHUB_CRED)),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        runner._execute(rec, plan, workdir, lease_note="")

    res = claim_state_mod.get_store().try_acquire(
        "Runner_Dashboard", 202, agent="codex", session="next-lane", kind="pr"
    )
    assert res.acquired is True


@pytest.mark.parametrize("record_session", [False, True])
@pytest.mark.parametrize("existing", ["absent", "live", "expired"])
def test_missing_cursor_staff_token_cannot_mint_adopt_or_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_session: bool, existing: str
) -> None:
    """Even the expected session name cannot prove ownership of an epoch."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block
    from staff.dispatch_self_claim import expected_staff_session

    from staff import lease

    path = tmp_path / "path_leases.sqlite3"
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(path))
    _, store, rec = _runner(tmp_path)
    plan = dataclasses.replace(_cursor_plan(), lease_ritual=True)
    repo, session = "Runner_Dashboard", expected_staff_session(rec.id)
    if record_session:
        store.update_run(rec.id, lease_id=session)
    claims = claim_state_mod.get_store()
    if existing != "absent":
        assert claims.try_acquire(repo, 101, agent=plan.provider, session=session).acquired
        if existing == "expired":
            claims._execute("UPDATE issue_claims SET expires_at = 1")
    before = claims.claim_log(repo, 101)
    try:
        assert not cursor_pre_launch_or_block(store, plan, rec, 600.0)
    finally:
        cursor_finalize_on_publish(store, rec.id)
    blocked = store.get_run(rec.id)
    assert blocked is not None and blocked.failure_class == "cursor_path_lease_blocked"
    with patch.object(lease, "rm_root", return_value=tmp_path), patch.object(lease, "run_module") as remote:
        lease.release(store, rec.id, repo=repo, issue="101", agent=plan.provider, reason="blocked")
    remote.assert_not_called()
    assert claims.claim_log(repo, 101) == before
    assert not path.exists()


@pytest.mark.parametrize("cancelled", [False, True], ids=["blocked", "cancelled"])
@pytest.mark.parametrize("binding", ["another-run", "missing", "negative", "malformed", "own"])
def test_cursor_cleanup_only_releases_its_own_valid_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binding: str, cancelled: bool
) -> None:
    """The worker always releases, even if cancellation precedes the launch check."""
    from coordination.cursor_dispatch_lease import cursor_pre_launch_or_block
    from staff.dispatch_self_claim import expected_staff_session

    from staff import lease

    path = tmp_path / "path_leases.sqlite3"
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(path))
    _, store, rec = _runner(tmp_path)
    plan = dataclasses.replace(_cursor_plan(), lease_ritual=True)
    repo = "Runner_Dashboard"
    session = expected_staff_session("another-run" if binding == "another-run" else rec.id)
    claims = claim_state_mod.get_store()
    ritual = claims.try_acquire(repo, 101, agent=plan.provider, session=session)
    assert ritual.acquired
    token = {"missing": None, "negative": -1, "malformed": "invalid"}.get(binding, ritual.token)
    store.update_run(rec.id, lease_id=session, lease_token=token)
    if binding == "own":
        with closing(PathLeaseStore(path)) as mirror:
            mirror.acquire(plan.repo, "issue:101", "other-owner", 600.0)
    before = claims.read(repo, 101)
    if cancelled:
        from staff.run_status import RunStatus, transition_to

        transition_to(store, rec.id, RunStatus.CANCELLED)
    else:
        assert not cursor_pre_launch_or_block(store, plan, rec, 600.0)
    with patch.object(lease, "rm_root", return_value=tmp_path), patch.object(lease, "run_module") as remote:
        lease.release(
            store,
            rec.id,
            repo=repo,
            issue="101",
            agent=plan.provider,
            reason=lease.release_reason(store.get_run(rec.id)),
        )
    if binding == "own":
        assert [call.args[0] for call in remote.call_args_list] == ["agent_communicate", "release_agent_lease"]
        assert claims.read(repo, 101) is None
    else:
        remote.assert_not_called()
        assert claims.read(repo, 101) == before


def test_popen_exception_releases_cursor_claim_state_epoch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blocking 3: abnormal exit after pre-launch releases claim_state epoch in finally."""
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    runner, store, rec = _runner(tmp_path)
    plan = _cursor_plan()
    workdir = tmp_path / "work"
    workdir.mkdir()

    with (
        patch(
            "staff.cloud_dispatch.resolve_execute_launch",
            return_value=(["cursor-agent"], "cursor-agent (cloud)", None),
        ),
        patch("staff.runner_ops.prepare_staff_run_github_env", return_value=(_FAKE_GITHUB_ENV, _FAKE_GITHUB_CRED)),
        patch("subprocess.Popen", side_effect=RuntimeError("boom")),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            runner._execute(rec, plan, workdir, lease_note="")

    res = claim_state_mod.get_store().try_acquire(
        "Runner_Dashboard", 101, agent="codex", session="retry-lane", kind="issue"
    )
    assert res.acquired is True


@pytest.mark.parametrize(
    ("store_cls", "method"),
    [
        (claim_state_mod.ClaimStateStore, "read"),
        (claim_state_mod.ClaimStateStore, "release"),
        (PathLeaseStore, "check"),
        (PathLeaseStore, "release"),
    ],
)
def test_lease_store_failure_never_skips_the_rest_of_run_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store_cls: type, method: str
) -> None:
    """A locked lease database must not skip token revocation or worktree cleanup, or hide the run's own error."""
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    runner, _, rec = _runner(tmp_path)
    workdir = tmp_path / "work"
    workdir.mkdir()

    locked = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))

    def fail_after_preflight(*args: Any, **kwargs: Any) -> None:
        # Inject the fault during cleanup only. Launch now reads both stores too.
        monkeypatch.setattr(store_cls, method, locked)
        raise RuntimeError("boom")

    with (
        patch(
            "staff.cloud_dispatch.resolve_execute_launch",
            return_value=(["cursor-agent"], "cursor-agent (cloud)", None),
        ),
        patch("staff.runner_ops.prepare_staff_run_github_env", return_value=(_FAKE_GITHUB_ENV, _FAKE_GITHUB_CRED)),
        patch("subprocess.Popen", side_effect=fail_after_preflight),
        patch("staff.runner.revoke_run_token") as revoke,
        patch("staff.runner.workspace.finalize_run_worktree") as finalize_worktree,
    ):
        with pytest.raises(RuntimeError, match="boom"):
            runner._execute(rec, _cursor_plan(), workdir, lease_note="")

    locked.assert_called_once()
    revoke.assert_called_once_with(rec.id)
    finalize_worktree.assert_called_once()


@pytest.mark.parametrize("race", ["none", "new-binding", "write-error"])
def test_cursor_reclaim_persists_epoch_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    """Only the original run binding may take the reclaimed epoch into staff cleanup."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block
    from staff.dispatch_self_claim import expected_staff_session

    from staff import lease

    path = tmp_path / "path_leases.sqlite3"
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(path))
    _, store, rec = _runner(tmp_path)
    plan = dataclasses.replace(_cursor_plan(), lease_ritual=True)
    repo, session = "Runner_Dashboard", expected_staff_session(rec.id)
    claims = claim_state_mod.get_store()
    ritual = claims.try_acquire(repo, 101, agent=plan.provider, session=session)
    store.update_run(rec.id, lease_id=session, lease_token=ritual.token)
    claims._execute("UPDATE issue_claims SET expires_at = 1")
    acquire = PathLeaseStore.acquire

    def interleave(mirror: PathLeaseStore, *args: Any, **kwargs: Any) -> Any:
        record = acquire(mirror, *args, **kwargs)
        if race == "new-binding":
            store.update_run(rec.id, lease_token=ritual.token + 2)
        elif race == "write-error":
            store._conn.execute(
                "CREATE TRIGGER refuse BEFORE UPDATE OF lease_token ON runs "
                "BEGIN SELECT RAISE(ABORT, 'cannot persist epoch'); END"
            )
        return record

    with patch.object(PathLeaseStore, "acquire", interleave):
        try:
            if race == "write-error":
                with pytest.raises(sqlite3.IntegrityError, match="cannot persist epoch"):
                    cursor_pre_launch_or_block(store, plan, rec, 600.0)
            else:
                assert cursor_pre_launch_or_block(store, plan, rec, 600.0) is (race == "none")
        finally:
            cursor_finalize_on_publish(store, rec.id)

    saved = store.get_run(rec.id)
    assert saved is not None and saved.lease_id == session
    assert saved.lease_token == ritual.token + {"none": 1, "new-binding": 2, "write-error": 0}[race]
    with closing(PathLeaseStore(path)) as mirror:
        assert mirror.check(plan.repo, "issue:101") is None
    if race == "none":
        with patch.object(lease, "rm_root", return_value=tmp_path), patch.object(lease, "run_module") as remote:
            lease.release(store, rec.id, repo=repo, issue="101", agent=plan.provider, reason="done")
        assert [call.args[0] for call in remote.call_args_list] == ["agent_communicate", "release_agent_lease"]
    assert claims.read(repo, 101) is None
    assert claims.verify_claim_lineage(repo, 101).consistent


def test_preflight_read_failure_prevents_launch_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    runner, _, rec = _runner(tmp_path)
    with (
        patch("staff.cloud_dispatch.resolve_execute_launch", return_value=(["cursor-agent"], "cursor", None)),
        patch("staff.runner_ops.prepare_staff_run_github_env", return_value=(_FAKE_GITHUB_ENV, _FAKE_GITHUB_CRED)),
        patch.object(PathLeaseStore, "check", side_effect=sqlite3.OperationalError("database is locked")),
        patch("subprocess.Popen") as popen,
        patch("staff.runner.revoke_run_token") as revoke,
        patch("staff.runner.workspace.finalize_run_worktree") as finalize_worktree,
        pytest.raises(sqlite3.OperationalError, match="database is locked"),
    ):
        runner._execute(rec, _cursor_plan(), tmp_path, lease_note="")

    popen.assert_not_called()
    revoke.assert_called_once_with(rec.id)
    finalize_worktree.assert_called_once()
    assert claim_state_mod.get_store().read("Runner_Dashboard", 101) is None


@pytest.mark.parametrize(
    "change",
    [
        "claim-expired",
        "claim-closed",
        "claim-replaced",
        "mirror-expired",
        "mirror-closed",
        "mirror-replaced",
        "renewed",
    ],
)
def test_finalize_checks_the_registered_launch_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The same run name can hold a successor. Report loss once and never free the successor."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block

    db_path = tmp_path / "path_leases.sqlite3"
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(db_path))
    _, store, rec = _runner(tmp_path)
    plan = _cursor_plan()
    assert cursor_pre_launch_or_block(store, plan, rec, 600.0)
    claims = claim_state_mod.get_store()
    repo, scope = "Runner_Dashboard", "issue:101"
    with closing(PathLeaseStore(db_path)) as mirror:
        original = mirror.check(plan.repo, scope)
        assert original is not None
        if change == "claim-expired":
            claims._execute("UPDATE issue_claims SET expires_at = 1")
        elif change in {"claim-closed", "claim-replaced"}:
            assert claims.release(repo, 101, agent=plan.provider, session=rec.id, token=1)
            if change == "claim-replaced":
                assert claims.try_acquire(repo, 101, agent=plan.provider, session=rec.id).token == 2
        elif change == "mirror-expired":
            mirror._execute("UPDATE path_leases SET expires_at = 1")
        elif change in {"mirror-closed", "mirror-replaced"}:
            mirror.release(original.lease_id, rec.id)
            if change == "mirror-replaced":
                replacement = mirror.acquire(plan.repo, scope, rec.id, 60, run_id=original.run_id)
        else:
            assert claims.try_acquire(repo, 101, agent=plan.provider, session=rec.id).renewed
            mirror.renew(original.lease_id, rec.id, 60)

        cursor_finalize_on_publish(store, rec.id)
        cursor_finalize_on_publish(store, rec.id)
        events = [e for e in store.events_after(rec.id) if e["kind"] == "lease"]
        assert len(events) == (0 if change == "renewed" else 1)
        row = claims.read(repo, 101)
        assert (row.token if row else None) == (2 if change == "claim-replaced" else None)
        assert mirror.check(plan.repo, scope) == (replacement if change == "mirror-replaced" else None)


@pytest.mark.parametrize("replaced", ["claim", "mirror", "both"])
def test_finalize_reports_takeover_after_last_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: str
) -> None:
    """A second writer can win after both rechecks but before either fenced release."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block

    path = tmp_path / "path_leases.sqlite3"
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(path))
    _, store, rec = _runner(tmp_path)
    plan = _cursor_plan()
    assert cursor_pre_launch_or_block(store, plan, rec, 600.0)
    claims = claim_state_mod.get_store()
    repo, scope = "Runner_Dashboard", "issue:101"
    with (
        closing(PathLeaseStore(path)) as mirror,
        closing(claim_state_mod.ClaimStateStore(tmp_path / "claim_state.sqlite3")) as writer,
    ):
        original = mirror.check(plan.repo, scope)
        assert original is not None
        read = claims.read

        def takeover(*args: Any, **kwargs: Any) -> claim_state_mod.ClaimRow | None:
            row = read(*args, **kwargs)
            if replaced in {"mirror", "both"}:
                mirror.release(original.lease_id, rec.id)
                mirror.acquire(plan.repo, scope, rec.id, 60, run_id=original.run_id)
            if replaced in {"claim", "both"}:
                assert writer.release(repo, 101, agent=plan.provider, session=rec.id, token=1)
                assert writer.try_acquire(repo, 101, agent=plan.provider, session=rec.id).token == 2
            return row

        with patch.object(claims, "read", side_effect=takeover):
            cursor_finalize_on_publish(store, rec.id)
        cursor_finalize_on_publish(store, rec.id)
        row = claims.read(repo, 101)
        assert (row.token if row else None) == (None if replaced == "mirror" else 2)
        live = mirror.check(plan.repo, scope)
        if replaced == "claim":
            assert live is None
        else:
            assert live is not None and live.lease_id != original.lease_id
        assert len([e for e in store.events_after(rec.id) if e["kind"] == "lease"]) == 1


@pytest.mark.parametrize("change", ["live", "expired", "replaced"])
def test_locked_mirror_does_not_hide_loss_of_ritual_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The hook cannot rely on its release to detect loss of a staff-owned claim."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block
    from staff.dispatch_self_claim import expected_staff_session

    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    _, store, rec = _runner(tmp_path)
    plan = dataclasses.replace(_cursor_plan(), lease_ritual=True)
    claims = claim_state_mod.get_store()
    session = expected_staff_session(rec.id)
    repo = "Runner_Dashboard"
    ritual = claims.try_acquire(repo, 101, agent=plan.provider, session=session)
    store.update_run(rec.id, lease_id=session, lease_token=ritual.token)
    assert cursor_pre_launch_or_block(store, plan, rec, 600.0)
    if change == "expired":
        claims._execute("UPDATE issue_claims SET expires_at = 1")
    elif change == "replaced":
        assert claims.release(repo, 101, agent=plan.provider, session=session, token=ritual.token)
        assert claims.try_acquire(repo, 101, agent=plan.provider, session=session).token > ritual.token

    before = claims.read(repo, 101)
    with patch.object(PathLeaseStore, "check", side_effect=sqlite3.OperationalError("database is locked")):
        cursor_finalize_on_publish(store, rec.id)
        cursor_finalize_on_publish(store, rec.id)

    assert claims.read(repo, 101) == before
    events = [e for e in store.events_after(rec.id) if e["kind"] == "lease"]
    assert len(events) == (0 if change == "live" else 1)


@pytest.mark.parametrize("renewed", [True, False], ids=["renewed", "expired"])
@pytest.mark.parametrize("locked", [True, False], ids=["locked", "readable"])
def test_finalize_rechecks_elapsed_mirror_deadline_after_slow_claim_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renewed: bool, locked: bool
) -> None:
    """Only a real expiry counts if the first mirror deadline passes during a claim read."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block

    path = tmp_path / "path_leases.sqlite3"
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(path))
    _, store, rec = _runner(tmp_path)
    plan = _cursor_plan()
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    assert cursor_pre_launch_or_block(store, plan, rec, 600.0)
    claims = claim_state_mod.get_store()
    read = claims.read
    with closing(PathLeaseStore(path)) as mirror:
        original = mirror.check(plan.repo, "issue:101")
        assert original is not None
        deadline = mirror.renew(original.lease_id, rec.id, 1).expires_at

        def slow_read(*args: Any, **kwargs: Any) -> claim_state_mod.ClaimRow | None:
            nonlocal now
            if renewed:
                mirror.renew(original.lease_id, rec.id, 60)
            now = deadline
            if locked:
                raise sqlite3.OperationalError("database is locked")
            return read(*args, **kwargs)

        with patch.object(claims, "read", side_effect=slow_read):
            cursor_finalize_on_publish(store, rec.id)
        cursor_finalize_on_publish(store, rec.id)
        assert mirror.check(plan.repo, "issue:101") is None

    assert claims.read("Runner_Dashboard", 101) is None
    events = [e for e in store.events_after(rec.id) if e["kind"] == "lease"]
    assert len(events) == (0 if renewed else 1)


@pytest.mark.parametrize("change", ["renewed", "expired", "replaced"])
def test_finalize_confirms_claim_deadline_crossed_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A reader can be descheduled after fetching the old deadline while another connection renews it."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block

    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    _, store, rec = _runner(tmp_path)
    plan = _cursor_plan()
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    assert cursor_pre_launch_or_block(store, plan, rec, 600.0)
    claims = claim_state_mod.get_store()
    repo = "Runner_Dashboard"
    with closing(claim_state_mod.ClaimStateStore(tmp_path / "claim_state.sqlite3")) as writer:
        original = writer.try_acquire(repo, 101, agent=plan.provider, session=rec.id, reserve_ttl_s=1)
        assert original.renewed
        read = claims.read
        deadline = now + 1
        concurrent: list[claim_state_mod.AcquireResult] = []

        def delayed_read(*args: Any, **kwargs: Any) -> claim_state_mod.ClaimRow | None:
            nonlocal now
            row = read(*args, **kwargs)
            if now < deadline:
                if change == "renewed":
                    concurrent.append(
                        writer.try_acquire(repo, 101, agent=plan.provider, session=rec.id, reserve_ttl_s=60)
                    )
                now = deadline
                if change == "replaced":
                    concurrent.append(writer.try_acquire(repo, 101, agent=plan.provider, session=rec.id))
            return row

        with patch.object(claims, "read", side_effect=delayed_read):
            cursor_finalize_on_publish(store, rec.id)
        cursor_finalize_on_publish(store, rec.id)

    assert now == deadline
    if change != "expired":
        assert concurrent[0].acquired and concurrent[0].renewed == (change == "renewed")
    events = [e for e in store.events_after(rec.id) if e["kind"] == "lease"]
    assert len(events) == (0 if change == "renewed" else 1)
    live = claims.read(repo, 101)
    assert (live.token if live else None) == (original.token + 1 if change == "replaced" else None)


@pytest.mark.parametrize("renewed", [True, False], ids=["renewed", "expired"])
def test_finalize_confirms_mirror_expiry_during_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renewed: bool
) -> None:
    """A mirror reader may fetch the old row just before a second connection renews it."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block

    path = tmp_path / "path_leases.sqlite3"
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(path))
    _, store, rec = _runner(tmp_path)
    plan = _cursor_plan()
    assert cursor_pre_launch_or_block(store, plan, rec, 600.0)
    with closing(PathLeaseStore(path)) as writer, patch("path_lease_store.time") as clock:
        clock.time.return_value = time.time()
        original = writer.check(plan.repo, "issue:101")
        assert original is not None
        deadline = writer.renew(original.lease_id, rec.id, 1).expires_at

        def after_fetch() -> float:
            # check() samples the clock after fetching the row. Renew before the old deadline.
            clock.time.side_effect = None
            if renewed:
                writer.renew(original.lease_id, rec.id, 60)
            clock.time.return_value = deadline
            return deadline

        clock.time.side_effect = after_fetch
        cursor_finalize_on_publish(store, rec.id)
        assert clock.time.return_value == deadline
        assert writer.check(plan.repo, "issue:101") is None

    events = [e for e in store.events_after(rec.id) if e["kind"] == "lease"]
    assert len(events) == (0 if renewed else 1)


@pytest.mark.parametrize("during_admission", [False, True], ids=["before-launch", "before-write"])
def test_cursor_launch_cannot_adopt_a_newer_staff_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_admission: bool
) -> None:
    """A second connection can replace the claim without changing the staff session."""
    from staff.dispatch_self_claim import expected_staff_session

    path = tmp_path / "path_leases.sqlite3"
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(path))
    runner, store, rec = _runner(tmp_path)
    repo = "Runner_Dashboard"
    plan = dataclasses.replace(_cursor_plan(), repo=repo, lease_ritual=True)
    session = expected_staff_session(rec.id)
    claims = claim_state_mod.get_store()
    original = claims.try_acquire(repo, 101, agent=plan.provider, session=session)
    store.update_run(rec.id, lease_id=session, lease_token=original.token)
    successor = None

    def replace_claim() -> None:
        nonlocal successor
        with closing(claim_state_mod.ClaimStateStore(tmp_path / "claim_state.sqlite3")) as writer:
            assert writer.release(repo, 101, agent=plan.provider, session=session, token=original.token)
            replacement = writer.try_acquire(repo, 101, agent=plan.provider, session=session, reserve_ttl_s=90)
            assert replacement.token == original.token + 1
            successor = writer.read(repo, 101)

    begin = claims._write_transaction

    def before_write() -> Any:
        if during_admission and successor is None:
            replace_claim()
        return begin()

    if not during_admission:
        replace_claim()
    with (
        patch.object(claims, "_write_transaction", side_effect=before_write),
        patch("staff.cloud_dispatch.resolve_execute_launch", return_value=(["cursor-agent"], "cursor", None)),
        patch("staff.runner_ops.prepare_staff_run_github_env", return_value=(_FAKE_GITHUB_ENV, _FAKE_GITHUB_CRED)),
        patch("subprocess.Popen", side_effect=AssertionError("stale Cursor launch")) as popen,
        patch("staff.runner.revoke_run_token") as revoke,
        patch("staff.runner.workspace.finalize_run_worktree") as cleanup,
    ):
        runner._execute(rec, plan, tmp_path, lease_note="")
    popen.assert_not_called()
    revoke.assert_called_once_with(rec.id)
    cleanup.assert_called_once()
    updated = store.get_run(rec.id)
    assert updated is not None and updated.failure_class == "cursor_path_lease_blocked"
    assert successor is not None and claims.read(repo, 101) == successor
    decision = claims.claim_log(repo, 101)[-1]
    assert (decision["event"], decision["outcome"], decision["token"]) == ("stale_token", "rejected", 2)
    assert claims.verify_claim_lineage(repo, 101).consistent
    assert not path.exists()


@pytest.mark.parametrize("change", ["missing", "released", "invalid", "wrong-session", "foreign-expired", "live"])
def test_cursor_staff_binding_controls_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block
    from staff.dispatch_self_claim import expected_staff_session

    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    _, store, rec = _runner(tmp_path)
    plan = dataclasses.replace(_cursor_plan(), lease_ritual=True)
    repo = "Runner_Dashboard"
    session = expected_staff_session(rec.id)
    claims = claim_state_mod.get_store()
    if change != "missing":
        holder = "another" if change == "foreign-expired" else session
        assert claims.try_acquire(repo, 101, agent=plan.provider, session=holder).token == 1
    if change == "released":
        assert claims.release(repo, 101, agent=plan.provider, session=session, token=1)
    if change == "foreign-expired":
        claims._execute("UPDATE issue_claims SET expires_at = 1")
    store.update_run(
        rec.id, lease_id="wrong" if change == "wrong-session" else session, lease_token=0 if change == "invalid" else 1
    )
    before = claims.read(repo, 101)
    try:
        assert cursor_pre_launch_or_block(store, plan, rec, 600.0) is (change == "live")
    finally:
        cursor_finalize_on_publish(store, rec.id)
    if change == "live":
        live = claims.read(repo, 101)
        assert live is not None and live.token == 1 and live.session == session
        assert claims.claim_log(repo, 101)[-1]["event"] == "renewed"
    else:
        assert claims.read(repo, 101) == before
        assert not any(d["event"] in {"renewed", "reclaimed"} for d in claims.claim_log(repo, 101))


def test_missing_staff_run_cannot_use_the_pre_acquisition_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An absent run record is not evidence that the staff ritual was skipped."""
    from coordination.cursor_dispatch_lease import cursor_finalize_on_publish, cursor_pre_launch_or_block

    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    _, store, rec = _runner(tmp_path)
    plan = dataclasses.replace(_cursor_plan(), lease_ritual=True)
    with patch.object(store, "get_run", return_value=None):
        try:
            assert not cursor_pre_launch_or_block(store, plan, rec, 600.0)
        finally:
            cursor_finalize_on_publish(store, rec.id)
    assert claim_state_mod.get_store().claim_log("Runner_Dashboard", 101) == []
