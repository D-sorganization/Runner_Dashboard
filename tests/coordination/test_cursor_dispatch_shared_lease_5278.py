"""TDD contract tests: wire Cursor dispatch leases behind shared claim_state (#5278).

Single-authority invariant (Panel th_9ebcc1173f3a / #5278): Cursor cloud
dispatch (``coordination.cursor_dispatch_lease``) must contend on the same
shared ``claim_state.issue_claims`` table as operator claims, job-board claims,
and staff dispatch leases. ``PathLeaseStore`` stays a strict mirror (can make a
claim stricter, never grants alone).
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coordination import claim_state as claim_state_mod
from coordination import cursor_dispatch_lease as cursor_lease_mod
from path_lease_store import PathLeaseRecord, PathLeaseStore, default_path_lease_db_path
from staff.dispatch_self_claim import expected_staff_session
from staff.plan import RunPlan
from staff.store import RunRecord, RunStore

pytestmark = pytest.mark.unit

BARE_REPO = "Runner_Dashboard"
FULL_REPO = f"D-sorganization/{BARE_REPO}"
ITEM_NUM = 5278


@pytest.fixture(autouse=True)
def _isolated_lease_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    claim_state_mod.reset_claim_state_store()
    cursor_lease_mod._active_leases.clear()
    try:
        yield
    finally:
        cursor_lease_mod._active_leases.clear()
        claim_state_mod.reset_claim_state_store()


def _expire_claim_state(kind: str, number: int = ITEM_NUM) -> None:
    store = claim_state_mod.get_store()
    store._execute(
        "UPDATE issue_claims SET expires_at = 1 WHERE repo = ? AND kind = ? AND issue = ?",
        (BARE_REPO.casefold(), kind, number),
    )


@pytest.mark.parametrize(
    ("kind", "issue_num", "pr_num"),
    [("issue", ITEM_NUM, None), ("pr", None, ITEM_NUM)],
)
def test_cursor_pre_launch_blocked_when_claim_state_holds_issue_or_pr(
    kind: str, issue_num: int | None, pr_num: int | None
) -> None:
    """A live claim_state holder (even via bare repo name) blocks Cursor pre-launch."""
    store = claim_state_mod.get_store()
    existing = store.try_acquire(BARE_REPO, ITEM_NUM, agent="claude", session="claude-1", kind=kind)
    assert existing.acquired and existing.token == 1

    lease = cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, issue_num, pr_num, "run-cursor-1", 3600.0)
    assert lease is None

    # Mirror was never acquired, and claim_state still belongs to the original holder.
    path_store = PathLeaseStore(default_path_lease_db_path())
    assert path_store.check(FULL_REPO, f"{kind}:{ITEM_NUM}") is None
    row = store.read(BARE_REPO, ITEM_NUM, kind=kind)
    assert row is not None and row.agent == "claude" and row.session == "claude-1" and row.token == 1
    rejected = [e for e in store.claim_log(BARE_REPO, ITEM_NUM, kind=kind) if e["outcome"] == "rejected"]
    assert [e["event"] for e in rejected] == ["held"]
    assert store.verify_claim_lineage(BARE_REPO, ITEM_NUM, kind=kind).consistent is True


@pytest.mark.parametrize(
    ("kind", "issue_num", "pr_num"),
    [("issue", ITEM_NUM, None), ("pr", None, ITEM_NUM)],
)
def test_cursor_pre_launch_fences_claim_state_against_other_lanes(
    kind: str, issue_num: int | None, pr_num: int | None
) -> None:
    """Cursor's pre-launch lease occupies claim_state; release frees it without rewinding epoch."""
    lease = cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, issue_num, pr_num, "run-cursor-1", 3600.0)
    assert lease is not None

    store = claim_state_mod.get_store()
    rival = store.try_acquire(BARE_REPO, ITEM_NUM, agent="codex", session="codex-1", kind=kind)
    assert rival.acquired is False
    assert rival.holder_agent == "cursor-agent"

    cursor_lease_mod.release_lease_quietly(lease)
    assert store.read(BARE_REPO, ITEM_NUM, kind=kind) is None

    after = store.try_acquire(BARE_REPO, ITEM_NUM, agent="codex", session="codex-1", kind=kind)
    assert after.acquired is True and after.token == 2
    audit = store.verify_claim_lineage(BARE_REPO, ITEM_NUM, kind=kind)
    assert audit.consistent, audit.violations


def test_expired_cursor_lease_reclaim_blocks_publish_and_stale_release_keeps_successor() -> None:
    """After expiry + reclaim in claim_state, pre-publish fails and late release cannot free epoch 2."""
    lease = cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, None, ITEM_NUM, "run-cursor-1", 60.0)
    assert lease is not None

    store = claim_state_mod.get_store()
    _expire_claim_state("pr", ITEM_NUM)
    successor = store.try_acquire(BARE_REPO, ITEM_NUM, agent="codex", session="codex-2", kind="pr")
    assert successor.acquired is True and successor.token == 2

    # Pre-publish check MUST notice the claim_state takeover even if PathLeaseStore wasn't touched.
    assert cursor_lease_mod.pre_publish_lease_recheck(FULL_REPO, None, ITEM_NUM, "run-cursor-1") is False

    # Late token-fenced release must NOT free codex-2's epoch 2.
    cursor_lease_mod.release_lease_quietly(lease)
    live = store.read(BARE_REPO, ITEM_NUM, kind="pr")
    assert live is not None and live.agent == "codex" and live.session == "codex-2" and live.token == 2
    audit = store.verify_claim_lineage(BARE_REPO, ITEM_NUM, kind="pr")
    assert audit.consistent, audit.violations


def test_path_lease_conflict_rolls_back_fresh_claim_state_epoch() -> None:
    """When PathLeaseStore mirror rejects, the newly-minted claim_state epoch is rolled back cleanly."""
    path_store = PathLeaseStore(default_path_lease_db_path())
    path_store.acquire(FULL_REPO, f"issue:{ITEM_NUM}", "external-holder", 3600.0)

    lease = cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, ITEM_NUM, None, "run-cursor-1", 3600.0)
    assert lease is None

    store = claim_state_mod.get_store()
    assert store.read(BARE_REPO, ITEM_NUM, kind="issue") is None
    audit = store.verify_claim_lineage(BARE_REPO, ITEM_NUM, kind="issue")
    assert audit.consistent, audit.violations


def test_concurrent_cursor_and_lane_race_for_same_pr_produces_one_winner() -> None:
    """Two concurrent actors (Cursor dispatch vs claim_state lane) racing one PR yield one winner."""
    barrier = threading.Barrier(2)
    winners: list[str] = []
    lock = threading.Lock()

    def cursor_actor() -> None:
        barrier.wait(timeout=5)
        lease = cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, None, ITEM_NUM, "run-cursor-race", 3600.0)
        if lease is not None:
            with lock:
                winners.append("cursor")

    def lane_actor() -> None:
        barrier.wait(timeout=5)
        res = claim_state_mod.get_store().try_acquire(
            BARE_REPO, ITEM_NUM, agent="claude", session="claude-race", kind="pr"
        )
        if res.acquired:
            with lock:
                winners.append("claude")

    threads = [threading.Thread(target=cursor_actor), threading.Thread(target=lane_actor)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(winners) == 1
    audit = claim_state_mod.get_store().verify_claim_lineage(BARE_REPO, ITEM_NUM, kind="pr")
    assert audit.consistent, audit.violations


def test_staff_lease_ritual_run_does_not_self_block_or_drop_ritual_lease_early(tmp_path: Path) -> None:
    """A Cursor run whose staff lease_ritual already holds claim_state reuses it and leaves release to ritual."""
    run_store = RunStore(tmp_path / "runs.db")
    rec = RunRecord(
        id="run-cursor-ritual",
        role="maintenance",
        provider="cursor-agent",
        model="default",
        machine="local",
        repo=FULL_REPO,
        target_kind="issue",
        target_ref=f"#{ITEM_NUM}",
        prompt="test",
    )
    run_store.create_run(rec)
    plan = RunPlan(
        role="maintenance",
        provider="cursor-agent",
        model="default",
        repo=FULL_REPO,
        target_kind="issue",
        target_ref=f"#{ITEM_NUM}",
        operator_prompt="",
        prompt="test",
        argv=[],
        branch="",
        lease_ritual=True,
        execution_mode="cloud",
    )

    store = claim_state_mod.get_store()
    ritual_session = expected_staff_session(rec.id)
    ritual_cas = store.try_acquire(BARE_REPO, ITEM_NUM, agent="cursor-agent", session=ritual_session, kind="issue")
    assert ritual_cas.acquired and ritual_cas.token == 1
    run_store.update_run(rec.id, lease_id=ritual_session, lease_token=ritual_cas.token)

    assert cursor_lease_mod.cursor_pre_launch_or_block(run_store, plan, rec, 600.0) is True
    row = store.read(BARE_REPO, ITEM_NUM, kind="issue")
    assert row is not None and row.token == 1 and row.session == ritual_session

    cursor_lease_mod.cursor_finalize_on_publish(run_store, rec.id)
    # PathLeaseStore mirror is freed, while lease_ritual's claim_state epoch stays live for finally: release().
    assert PathLeaseStore(default_path_lease_db_path()).check(FULL_REPO, f"issue:{ITEM_NUM}") is None
    still_live = store.read(BARE_REPO, ITEM_NUM, kind="issue")
    assert still_live is not None and still_live.token == 1 and still_live.session == ritual_session
    assert store.verify_claim_lineage(BARE_REPO, ITEM_NUM, kind="issue").consistent is True


def test_pre_launch_and_pre_publish_enforce_dbc_preconditions() -> None:
    """Invalid repo, owner, or TTL fails fast with ValueError without writing either store."""
    with pytest.raises(ValueError, match="repo"):
        cursor_lease_mod.pre_launch_lease_recheck("   ", ITEM_NUM, None, "run-a", 60.0)
    with pytest.raises(ValueError, match="owner"):
        cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, ITEM_NUM, None, "   ", 60.0)
    with pytest.raises(ValueError, match="ttl_seconds"):
        cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, ITEM_NUM, None, "run-a", 0.0)
    with pytest.raises(ValueError, match="repo"):
        cursor_lease_mod.pre_publish_lease_recheck("  ", ITEM_NUM, None, "run-a")
    assert claim_state_mod.get_store().read(BARE_REPO, ITEM_NUM) is None


@pytest.mark.parametrize("renewal", [False, True])
def test_mirror_open_error_unwinds_only_a_fresh_claim(renewal: bool) -> None:
    store = claim_state_mod.get_store()
    if renewal:
        assert store.try_acquire(BARE_REPO, ITEM_NUM, agent="cursor-agent", session="run").acquired

    with (
        patch.object(cursor_lease_mod, "PathLeaseStore", side_effect=OSError("mirror unavailable")),
        pytest.raises(OSError, match="mirror unavailable"),
    ):
        cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, ITEM_NUM, None, "run", 60)

    row = store.read(BARE_REPO, ITEM_NUM)
    if renewal:
        assert row is not None and row.token == 1 and row.session == "run"
    else:
        assert row is None
    assert store.verify_claim_lineage(BARE_REPO, ITEM_NUM).consistent


@pytest.mark.parametrize("change", ["expired", "released", "same-session", "other-lane", "mirror-replaced"])
def test_launch_rechecks_both_generations_after_mirror_acquisition(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Interleave a real store change before the mirror call returns, without timing sleeps."""
    store = claim_state_mod.get_store()
    acquire = PathLeaseStore.acquire
    scope = f"pr:{ITEM_NUM}"

    def interleave(mirror: PathLeaseStore, *args: Any, **kwargs: Any) -> PathLeaseRecord:
        record = acquire(mirror, *args, **kwargs)
        if change == "mirror-replaced":
            mirror.release(record.lease_id, "run")
            acquire(mirror, FULL_REPO, scope, "run", 60)
        elif change == "released":
            assert store.release(BARE_REPO, ITEM_NUM, kind="pr", agent="cursor-agent", session="run", token=1)
        else:
            _expire_claim_state("pr")
            if change != "expired":
                agent = "cursor-agent" if change == "same-session" else "codex"
                successor = store.try_acquire(BARE_REPO, ITEM_NUM, kind="pr", agent=agent, session="run")
                assert successor.acquired and successor.token == 2
        return record

    monkeypatch.setattr(PathLeaseStore, "acquire", interleave)
    assert cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, None, ITEM_NUM, "run", 60) is None

    row = store.read(BARE_REPO, ITEM_NUM, kind="pr")
    if change in {"same-session", "other-lane"}:
        assert row is not None and row.token == 2
    else:
        assert row is None
    with closing(PathLeaseStore(default_path_lease_db_path())) as mirror:
        live = mirror.check(FULL_REPO, scope)
        if change == "mirror-replaced":
            assert live is not None and live.epoch == 2
        else:
            assert live is None
    assert store.verify_claim_lineage(BARE_REPO, ITEM_NUM, kind="pr").consistent


def test_authority_read_error_frees_both_fresh_reservations() -> None:
    store = claim_state_mod.get_store()
    with patch.object(store, "read", side_effect=OSError("read failed")), pytest.raises(OSError, match="read failed"):
        cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, ITEM_NUM, None, "run", 60)
    assert store.read(BARE_REPO, ITEM_NUM) is None
    with closing(PathLeaseStore(default_path_lease_db_path())) as mirror:
        assert mirror.check(FULL_REPO, f"issue:{ITEM_NUM}") is None


def test_new_claim_epoch_cannot_reuse_a_live_mirror_id_from_the_same_run() -> None:
    """A late release by the previous launch must never own its successor's mirror."""
    launch = cursor_lease_mod.pre_launch_lease_recheck
    first = launch(FULL_REPO, ITEM_NUM, None, "run", 60)
    assert first is not None
    _expire_claim_state("issue")
    assert launch(FULL_REPO, ITEM_NUM, None, "run", 60) is None
    assert claim_state_mod.get_store().read(BARE_REPO, ITEM_NUM) is None
    cursor_lease_mod.release_lease_quietly(first)
    retry = launch(FULL_REPO, ITEM_NUM, None, "run", 60)
    assert retry is not None and retry.lease_id != first.lease_id
    cursor_lease_mod.release_lease_quietly(retry)


def test_failed_renewal_check_preserves_previously_registered_lease() -> None:
    launch = cursor_lease_mod.pre_launch_lease_recheck
    first = launch(FULL_REPO, ITEM_NUM, None, "run", 60)
    assert first is not None
    with (
        patch.object(PathLeaseStore, "check", side_effect=OSError("check failed")),
        pytest.raises(OSError, match="check failed"),
    ):
        launch(FULL_REPO, ITEM_NUM, None, "run", 60)
    with closing(PathLeaseStore(default_path_lease_db_path())) as mirror:
        live = mirror.check(FULL_REPO, first.scope)
        assert live is not None and live.lease_id == first.lease_id
    store = claim_state_mod.get_store()
    row = store.read(BARE_REPO, ITEM_NUM)
    assert row is not None and row.token == 1
    cursor_lease_mod.release_lease_quietly(first)
    assert store.read(BARE_REPO, ITEM_NUM) is None


def test_ambiguous_mirror_does_not_authorize_cursor_publish() -> None:
    scope = f"issue:{ITEM_NUM}"
    with closing(PathLeaseStore(default_path_lease_db_path())) as mirror:
        ours = mirror.acquire(FULL_REPO, scope, "ours", 60)
        mirror._db.execute(
            "INSERT INTO path_leases (lease_id, repo, scope, owner, acquired_at, expires_at)"
            " VALUES ('old', ?, ?, 'another', ?, ?)",
            (FULL_REPO.lower(), scope, ours.acquired_at, ours.expires_at),
        )

    assert not cursor_lease_mod.pre_publish_lease_recheck(FULL_REPO, ITEM_NUM, None, "ours")
    assert cursor_lease_mod._check_launch_mirror(ours) == (True, None)
    assert cursor_lease_mod.pre_launch_lease_recheck(FULL_REPO, ITEM_NUM, None, "ours", 60) is None
    assert claim_state_mod.get_store().read(BARE_REPO, ITEM_NUM) is None


def test_reclaim_rechecks_the_mirror_after_saving_the_staff_epoch() -> None:
    """Writing the run can block long enough for a different mirror owner to take over."""
    claims = claim_state_mod.get_store()
    session = expected_staff_session("run")
    first = claims.try_acquire(BARE_REPO, ITEM_NUM, agent="cursor-agent", session=session)
    _expire_claim_state("issue")
    scope = f"issue:{ITEM_NUM}"
    with closing(PathLeaseStore(default_path_lease_db_path())) as writer:

        def persist(token: int) -> bool:
            assert token == first.token + 1
            original = writer.check(FULL_REPO, scope)
            assert original is not None
            writer.release(original.lease_id, "run")
            writer.acquire(FULL_REPO, scope, "successor", 60)
            return True

        result = cursor_lease_mod.pre_launch_lease_recheck(
            FULL_REPO,
            ITEM_NUM,
            None,
            "run",
            60,
            claim_session=session,
            owned_by_hook=False,
            expected_token=first.token,
            persist_reclaim=persist,
        )
        assert result is None
        live = writer.check(FULL_REPO, scope)
        assert live is not None and live.owner == "successor"
    assert claims.read(BARE_REPO, ITEM_NUM) is None
