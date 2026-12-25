"""#5301: the staff dispatch lease ritual must take the atomic tokened issue lease.

Production refill (``staff.lease.acquire``) decided admission from one live
``check_agent_claim`` read and then posted the lease comment — two concurrent
dispatches could both pass the check and both claim the same issue, and the
matching ``release`` retired whatever lease was current. The refill path must
instead mint the CAS lease token in the typed ``issue`` key space (exactly one
winner) and fence every release with it, the same binding the job-board path
received in #5345.
"""

from __future__ import annotations

import sys
from pathlib import Path

import coordination.claims as claims_mod
import pytest
from coordination import claim_state as claim_state_mod
from coordination.rm_scripts import ScriptResult
from staff.store import RunRecord, RunStore

from staff import claim_guard
from staff import lease as lease_mod
from tests.api.coordination_fake_rm import FakeRM, claim_status, lease_result, release_result

REPO = "Runner_Dashboard"
ISSUE = 5301
ISSUE_STR = str(ISSUE)
RUN_ID = "run-5301-atomic"
AGENT = "claude"
SESSION = f"staff-{RUN_ID}"
BRANCH = "claude/5301-lane"


def _row():
    return claim_state_mod.get_store().read(REPO, ISSUE, kind="issue")


@pytest.fixture
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeRM:
    fake = FakeRM(tmp_path / "rm")
    monkeypatch.setenv("STAFF_RM_ROOT", str(fake.root))
    monkeypatch.setenv("STAFF_RM_PYTHON", sys.executable)
    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    claims_mod.reset_locks()
    claim_guard.reset_applied()
    yield fake
    claims_mod.reset_locks()
    claim_guard.reset_applied()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RunStore:
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "runs.sqlite3"))
    return RunStore(tmp_path / "runs.sqlite3")


def _seed_run(store: RunStore, **fields: object) -> None:
    store.create_run(
        RunRecord(
            id=RUN_ID,
            role="issue-remediator",
            provider=AGENT,
            model=None,
            machine="test",
            repo=REPO,
            target_kind="issue",
            target_ref=f"#{ISSUE}",
            prompt="fix",
            branch=BRANCH,
            **fields,  # type: ignore[arg-type]
        )
    )


def _accept_flows(rm: FakeRM) -> None:
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result(agent=AGENT))
    rm.respond("agent_communicate:register", {"ok": True})


def test_acquire_blocks_when_durable_lease_is_held_racing_the_check(rm: FakeRM, store: RunStore) -> None:
    """Race window: ``check`` saw the issue free but a concurrent lane already minted the CAS lease.

    Exactly one lane may hold the issue, so the dispatch must block and must never post the
    lease comment — the durable typed lease, not the racy live read, decides.
    """
    _accept_flows(rm)
    claim_state_mod.acquire_compare_and_set(REPO, ISSUE, agent="codex", session="codex-live", kind="issue")
    _seed_run(store)

    note = lease_mod.acquire(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, branch=BRANCH)

    assert note is None
    rec = store.get_run(RUN_ID)
    assert rec is not None and rec.failure_class == "lease_blocked"
    assert "post_agent_lease" not in [name for name, _ in rm.calls()]
    assert _row() is not None and _row().agent == "codex"


def test_acquire_mints_and_persists_the_lease_token(rm: FakeRM, store: RunStore) -> None:
    _accept_flows(rm)
    _seed_run(store)

    note = lease_mod.acquire(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, branch=BRANCH)

    assert note is not None
    rec = store.get_run(RUN_ID)
    row = _row()
    assert rec is not None and row is not None
    assert rec.lease_token == row.token
    assert rec.lease_token is not None and rec.lease_token > 0


def test_acquire_renews_same_session_lease_with_the_same_token(rm: FakeRM, store: RunStore) -> None:
    """A retry for the same run session keeps its epoch; it must not double-mint or block itself."""
    _accept_flows(rm)
    _seed_run(store)
    first = claim_state_mod.acquire_compare_and_set(REPO, ISSUE, agent=AGENT, session=SESSION, kind="issue")

    note = lease_mod.acquire(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, branch=BRANCH)

    assert note is not None
    rec = store.get_run(RUN_ID)
    assert rec is not None and rec.lease_token == first.token
    assert _row() is not None and _row().token == first.token


def test_acquire_blocked_by_check_leaves_no_reservation(rm: FakeRM, store: RunStore) -> None:
    """A foreign GitHub hold blocks before the CAS step, so no row is minted for the loser."""
    rm.respond("check_agent_claim", {**claim_status(True, "codex", "active lease"), "session": "codex-other"})
    _seed_run(store)

    note = lease_mod.acquire(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, branch=BRANCH)

    assert note is None
    assert store.get_run(RUN_ID).failure_class == "lease_blocked"
    assert _row() is None


def test_acquire_post_failure_releases_its_own_reservation(rm: FakeRM, store: RunStore) -> None:
    """When the mirror post fails the run blocks; the token fence lets the next claimant in."""
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond(
        "post_agent_lease",
        lease_result(label=False, comment=False, errors=["HTTP 502"], agent=AGENT),
        rc=1,
    )
    _seed_run(store)

    note = lease_mod.acquire(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, branch=BRANCH)

    assert note is None
    assert store.get_run(RUN_ID).failure_class == "lease_blocked"
    assert _row() is None
    retry = claim_state_mod.acquire_compare_and_set(REPO, ISSUE, agent="jules", session="jules-live", kind="issue")
    assert retry.acquired


def test_release_fences_a_replacement_lease_with_the_stale_token(rm: FakeRM, store: RunStore) -> None:
    """Forged-record style: after this run's epoch was replaced, its release must retire nothing."""
    _accept_flows(rm)
    _seed_run(store)
    assert lease_mod.acquire(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, branch=BRANCH) is not None
    stale_token = store.get_run(RUN_ID).lease_token
    assert stale_token is not None

    # The reservation expires and a different lane takes a new epoch on the same issue.
    claim_state_mod.get_store().release(REPO, ISSUE, agent=AGENT, session=SESSION, kind="issue", token=stale_token)
    fresh = claim_state_mod.acquire_compare_and_set(REPO, ISSUE, agent="jules", session="jules-live", kind="issue")
    assert fresh.acquired and fresh.token > stale_token

    lease_mod.release(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, reason="released: status done")

    row = _row()
    assert row is not None and row.agent == "jules" and row.token == fresh.token


@pytest.mark.parametrize("replacement", ["before", "during", "absent"])
def test_stale_release_stops_before_next_mirror_write(
    rm: FakeRM, store: RunStore, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    """A retry with the same identity must not release a newer lease or its presence."""
    cas = claim_state_mod.get_store()
    first = cas.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    _seed_run(store, lease_id=SESSION, lease_token=first.token)

    def retire_epoch() -> None:
        assert cas.release(REPO, ISSUE, agent=AGENT, session=SESSION, token=first.token)
        if replacement != "absent":
            fresh = cas.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
            assert fresh.acquired and fresh.token > first.token

    if replacement == "during":
        invoke = lease_mod.run_module

        def replace_after_presence(name: str, *args: str, root: Path) -> ScriptResult:
            result = invoke(name, *args, root=root)
            if name == "agent_communicate":
                retire_epoch()
            return result

        monkeypatch.setattr(lease_mod, "run_module", replace_after_presence)
    else:
        retire_epoch()

    lease_mod.release(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, reason="done")

    assert [name for name, _ in rm.calls()] == (["agent_communicate"] if replacement == "during" else [])
    row = _row()
    if replacement == "absent":
        assert row is None
    else:
        assert row is not None and row.token > first.token
    assert any("stale" in event["text"] for event in store.events_after(RUN_ID))


def test_bound_release_refuses_an_unusable_issue_key(rm: FakeRM, store: RunStore) -> None:
    """A missing issue number must not turn a tokened run into an unbound release."""
    _seed_run(store, lease_id=SESSION, lease_token=1)
    lease_mod.release(store, RUN_ID, repo=REPO, issue="", agent=AGENT, reason="orphaned")
    assert not rm.calls()


def test_release_releases_the_matching_epoch(rm: FakeRM, store: RunStore) -> None:
    _accept_flows(rm)
    rm.respond("release_agent_lease", release_result())
    _seed_run(store)
    assert lease_mod.acquire(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, branch=BRANCH) is not None

    lease_mod.release(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, reason="completed: PR #1")

    assert _row() is None
    assert [name for name, _ in rm.calls()][-2:] == ["agent_communicate", "release_agent_lease"]


def test_release_refuses_forged_token_before_any_subprocess(tmp_path: Path, store: RunStore, monkeypatch) -> None:
    """DbC: a non-int lease_token in the record is a contract error, never an unfenced release."""
    from unittest.mock import Mock

    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    claims_mod.reset_locks()
    release_calls = Mock()
    monkeypatch.setattr(lease_mod, "run_module", release_calls)
    monkeypatch.setattr(lease_mod, "rm_root", lambda: tmp_path)
    store.create_run(
        RunRecord(
            id=RUN_ID,
            role="issue-remediator",
            provider=AGENT,
            model=None,
            machine="test",
            repo=REPO,
            target_kind="issue",
            target_ref=f"#{ISSUE}",
            prompt="fix",
            branch=BRANCH,
            lease_id=SESSION,
        )
    )
    store.update_run(RUN_ID, lease_token="forged")

    with pytest.raises(ValueError):
        lease_mod.release(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, reason="released: done")

    release_calls.assert_not_called()
    assert claim_state_mod.get_store().read(REPO, ISSUE, kind="issue") is None


def test_non_numeric_issue_skips_fencing_but_keeps_the_ritual(rm: FakeRM, store: RunStore) -> None:
    """A malformed issue cannot key the CAS table; the best-effort ritual must still run (#4156 parity)."""
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result(agent=AGENT))
    rm.respond("agent_communicate:register", {"ok": True})
    _seed_run(store)

    note = lease_mod.acquire(store, RUN_ID, repo=REPO, issue="not-a-number", agent=AGENT, branch=BRANCH)

    assert note is not None
    texts = [event["text"] for event in store.events_after(RUN_ID)]
    assert any("fencing skipped" in text for text in texts)


def test_legacy_run_without_token_releases_by_identity(rm: FakeRM, store: RunStore) -> None:
    """Runs recorded before the binding have no token: identity (agent+session) still releases."""
    _seed_run(store, lease_id=SESSION)
    claim_state_mod.acquire_compare_and_set(REPO, ISSUE, agent=AGENT, session=SESSION, kind="issue")
    rm.respond("release_agent_lease", release_result())
    rm.respond("agent_communicate:release", {"ok": True})

    lease_mod.release(store, RUN_ID, repo=REPO, issue=ISSUE_STR, agent=AGENT, reason="released: legacy")

    assert _row() is None
