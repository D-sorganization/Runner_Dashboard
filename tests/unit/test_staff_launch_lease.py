"""A staff run must still hold its recorded issue epoch at provider launch (#5507)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import closing, suppress
from pathlib import Path
from unittest.mock import patch

import pytest
from coordination import claim_state
from staff.adapters import ProviderAdapter
from staff.dispatch_self_claim import expected_staff_session
from staff.plan import RunPlan
from staff.runner import StaffRunner
from staff.store import RunRecord, RunStore

from staff import lease
from staff.roles import RoleSpec


@pytest.fixture
def claims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[claim_state.ClaimStateStore]:
    with closing(claim_state.ClaimStateStore(tmp_path / "claims.db")) as isolated:
        monkeypatch.setattr(claim_state, "get_store", lambda: isolated)
        yield isolated


@pytest.mark.parametrize(
    ("scenario", "bad_token"),
    [
        *((scenario, None) for scenario in ("expired", "replaced", "released", "live", "unbound")),
        *(("malformed", token) for token in ("forged", 0, -1, True, False, 1.0, 1.5, "1", 2**63, -(2**63) - 1)),
    ],
)
def test_launch_checks_the_persisted_lease_after_preparation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    bad_token: object,
    claims: claim_state.ClaimStateStore,
    request: pytest.FixtureRequest,
) -> None:
    """Even a new epoch for the same agent and session does not authorize the old run."""
    store = RunStore(tmp_path / "runs.db")
    request.addfinalizer(store.close)
    adapter = ProviderAdapter(provider_id="dummy", label="Test", executable="dummy", argv=(), lease_as="codex")
    role = RoleSpec(name="maintenance", title="Maintenance", providers=("dummy",), permissions={"lease": True})
    runner = StaffRunner(store=store, roles_loader=lambda: {role.name: role}, adapters={"dummy": adapter})
    repo, issue = "Tools", 42
    rec = RunRecord(
        id="launch-test",
        role=role.name,
        provider="dummy",
        model=None,
        machine="test",
        repo=repo,
        target_kind="issue",
        target_ref="#42",
        prompt="test",
    )
    store.create_run(rec)
    plan = RunPlan(
        role=role.name,
        provider=rec.provider,
        model=None,
        repo=repo,
        target_kind="issue",
        target_ref=rec.target_ref,
        operator_prompt="",
        prompt="test",
        argv=[],
        branch="",
        lease_ritual=True,
    )
    session = expected_staff_session(rec.id)
    agent = adapter.lease_agent
    if scenario != "unbound":
        token = claims.try_acquire(repo, issue, agent=agent, session=session).token
        # The worker's original rec predates the lease ritual.
        store.update_run(rec.id, lease_id=session, lease_token=token)

    original = claims.read(repo, issue)

    def finish_setup(*args: object, **kwargs: object) -> dict[str, str]:
        if scenario == "expired":
            row = claims.read(repo, issue)
            assert row is not None and row.expires_at is not None
            monkeypatch.setattr(time, "time", lambda: row.expires_at)
        elif scenario == "malformed":
            # True, 1.0 and "1" can all become epoch 1 in an INTEGER column.
            assert original is not None and original.token == 1
            store.update_run(rec.id, lease_token=bad_token)
        elif scenario in {"replaced", "released"}:
            assert claims.release(repo, issue, agent=agent, session=session, token=token)
            if scenario == "replaced":
                assert claims.try_acquire(repo, issue, agent=agent, session=session).token == token + 1
        return {}

    class LaunchAttempt(Exception):
        pass

    with (
        patch("staff.cloud_dispatch.resolve_execute_launch", return_value=(["dummy"], "dummy", None)),
        patch("staff.runner_ops.apply_staff_run_github_child_env", return_value={}),
        patch("staff.runner_ops.apply_staff_run_fleet_token", side_effect=finish_setup),
        patch("staff.runner.subprocess.Popen", side_effect=LaunchAttempt) as spawn,
        patch("staff.runner.revoke_run_token") as revoke,
        patch("staff.runner.workspace.finalize_run_worktree") as finalize,
    ):
        with suppress(LaunchAttempt):
            runner._execute(rec, plan, tmp_path, lease_note="")
    revoke.assert_called_once_with(rec.id)
    finalize.assert_called_once()
    if scenario in {"live", "unbound"}:
        spawn.assert_called_once()
    else:
        spawn.assert_not_called()
        updated = store.get_run(rec.id)
        assert updated is not None and updated.status == "blocked" and updated.failure_class == "lease_blocked"
        if scenario == "replaced":
            replacement = claims.read(repo, issue)
            assert replacement is not None and replacement.token == token + 1
        if scenario == "malformed":
            assert updated.ended_at and claims.read(repo, issue) == original
            # The worker releases in finally, even after a refused launch.
            with patch("staff.lease.rm_root", return_value=tmp_path), patch("staff.lease.run_module") as remote:
                lease.release(store, rec.id, repo=repo, issue=str(issue), agent=agent, reason="blocked")
            remote.assert_not_called()
            assert claims.read(repo, issue) == original
