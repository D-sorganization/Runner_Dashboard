"""Late heartbeats must not revive an expired job lease, even with stale RM evidence."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Self, TypedDict
from unittest.mock import Mock

import pytest
from coordination import claim_state, claims, job_board_lease, job_board_rows, jobs
from coordination.job_board_rows import JobLeaseRow

NOW = datetime(2026, 11, 22, tzinfo=UTC)
REPO, ISSUE, AGENT, SESSION = "Runner_Dashboard", 4598, "codex", "epoch-one"


class IdentityChange(TypedDict, total=False):
    repo: str
    agent: str
    session: str
    fence: int


class Clock(datetime):
    current = NOW

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(cls.current.timestamp(), tz)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[claim_state.ClaimStateStore]:
    database = claim_state.ClaimStateStore(tmp_path / "claims.sqlite3")
    monkeypatch.setattr(claim_state, "get_store", lambda: database)
    monkeypatch.setattr(job_board_lease, "datetime", Clock)
    monkeypatch.setattr(Clock, "current", NOW)
    clock = Mock(time=lambda: Clock.current.timestamp())
    monkeypatch.setattr(claim_state, "time", clock)
    monkeypatch.setattr(job_board_rows, "time", clock)
    yield database
    database.close()


def seed(store: claim_state.ClaimStateStore, seconds_remaining: float, *, tokened: bool = False) -> JobLeaseRow:
    fence = store.mint_fence(REPO, ISSUE)
    row = JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, NOW.timestamp() + seconds_remaining, 2)
    if tokened:
        token = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).token
        row = replace(row, lease_token=token)
    store.put_job_lease(row)
    return row


def remote_claim(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    check = Mock(return_value={"available": True, "held": True, "agent": AGENT, "session": SESSION})
    post = Mock(return_value={"result": {"expires_at": (NOW + timedelta(hours=2)).isoformat()}, "warnings": []})
    monkeypatch.setattr(claims, "check", check)
    monkeypatch.setattr(claims, "post_lease", post)
    return check, post


def beat(fence: int) -> dict[str, object]:
    return job_board_lease.heartbeat_job(REPO, ISSUE, agent=AGENT, session=SESSION, fence=fence)


@pytest.mark.parametrize("seconds_remaining", [0, -1, -3600])
def test_expired_heartbeat_never_reads_or_posts_remote_claim(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, seconds_remaining: float
) -> None:
    row = seed(store, seconds_remaining)
    check, post = remote_claim(monkeypatch)

    with pytest.raises(jobs.StaleFenceError, match="expired"):
        beat(row.fence)

    check.assert_not_called()
    post.assert_not_called()
    assert store.get_job_lease(REPO, ISSUE) == row


def test_live_heartbeat_renews_same_epoch(store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch) -> None:
    row = seed(store, 1)
    _, post = remote_claim(monkeypatch)

    assert beat(row.fence)["heartbeated"] is True

    post.assert_called_once()
    renewed = store.get_job_lease(REPO, ISSUE)
    assert renewed is not None and renewed.fence == row.fence
    assert renewed.expires_at == (NOW + timedelta(hours=2)).timestamp()


@pytest.mark.parametrize("tokened", [True, False], ids=["tokened", "legacy"])
def test_heartbeat_accepts_repo_case_change_only(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, tokened: bool
) -> None:
    row = seed(store, 60, tokened=tokened)
    _, post = remote_claim(monkeypatch)

    result = job_board_lease.heartbeat_job(REPO.lower(), ISSUE, agent=AGENT, session=SESSION, fence=row.fence)

    post.assert_called_once()
    assert result["heartbeated"] is True
    deadline = (NOW + timedelta(hours=2)).timestamp()
    assert store.list_job_leases() == [replace(row, expires_at=deadline)]
    claim = store.read(REPO, ISSUE)
    if tokened:
        assert claim is not None and claim.token == row.lease_token and claim.expires_at == deadline
    else:
        assert claim is None


@pytest.mark.parametrize("other", [{"repo": "other"}, {"agent": AGENT.upper()}, {"session": SESSION.upper()}])
def test_renewal_rejects_changed_identity(store: claim_state.ClaimStateStore, other: IdentityChange) -> None:
    row = seed(store, 60)
    with pytest.raises(ValueError, match="identity"):
        store.renew_job_lease(row, replace(row, **other), clock=NOW.timestamp)
    assert store.get_job_lease(REPO, ISSUE) == row


def test_forgotten_lease_cannot_be_recreated_by_heartbeat(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = seed(store, -1)
    store.forget_job_lease(row)
    check, post = remote_claim(monkeypatch)

    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)

    check.assert_not_called()
    post.assert_not_called()
    assert store.get_job_lease(REPO, ISSUE) is None


def test_fence_is_checked_after_entering_issue_lock(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = seed(store, 60)
    check, post = remote_claim(monkeypatch)

    @contextmanager
    def takeover_before_lock(repo: str, issue: int) -> Iterator[None]:
        store.mint_fence(repo, issue)
        yield

    monkeypatch.setattr(claims, "hold_issue", takeover_before_lock)
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)

    check.assert_not_called()
    post.assert_not_called()
    assert store.get_job_lease(REPO, ISSUE) == row


@pytest.mark.parametrize("changed", [{"agent": "claude"}, {"session": "epoch-two"}, {"fence": 99}])
def test_durable_owner_must_match_even_when_remote_claim_is_stale(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, changed: IdentityChange
) -> None:
    row = seed(store, 60)
    replacement = replace(row, **changed)
    store.put_job_lease(replacement)
    check, post = remote_claim(monkeypatch)

    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)

    check.assert_not_called()
    post.assert_not_called()
    assert store.get_job_lease(REPO, ISSUE) == replacement


@pytest.mark.parametrize("change", ["expiry", "takeover"])
def test_remote_lookup_cannot_renew_a_lease_that_became_stale(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    row = seed(store, 1)
    check, post = remote_claim(monkeypatch)

    def stale_remote_reply(*args: object) -> dict[str, object]:
        if change == "expiry":
            Clock.current = NOW + timedelta(seconds=1)
        else:
            store.mint_fence(REPO, ISSUE)
        return {"available": True, "held": True, "agent": AGENT, "session": SESSION}

    check.side_effect = stale_remote_reply
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)

    post.assert_not_called()
    assert store.get_job_lease(REPO, ISSUE) == row


def _mutate_during_post(monkeypatch: pytest.MonkeyPatch, mutate: object, *, renewed_expires: str | None = None) -> Mock:
    _, post = remote_claim(monkeypatch)
    expires = renewed_expires or (NOW + timedelta(hours=2)).isoformat()

    def reply(*args: object, **kwargs: object) -> dict[str, object]:
        mutate()  # type: ignore[operator]
        return {"result": {"expires_at": expires}, "warnings": []}

    post.side_effect = reply
    return post


def test_heartbeat_expired_during_post_is_fenced_at_write(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = seed(store, 60)
    _mutate_during_post(monkeypatch, lambda: setattr(Clock, "current", NOW + timedelta(seconds=61)))
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    assert store.get_job_lease(REPO, ISSUE) == row


def test_heartbeat_row_forgotten_during_post_is_not_recreated(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = seed(store, 3600)
    _mutate_during_post(monkeypatch, lambda: store.forget_job_lease(row))
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    assert store.get_job_lease(REPO, ISSUE) is None


def test_heartbeat_row_replaced_during_post_is_not_overwritten(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = seed(store, 3600)
    replacement = replace(row, session="epoch-two", fence=99, expires_at=row.expires_at + 7200)
    _mutate_during_post(monkeypatch, lambda: store.put_job_lease(replacement))
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    assert store.get_job_lease(REPO, ISSUE) == replacement


def test_legacy_heartbeat_cannot_renew_across_a_new_issue_claim(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = seed(store, 60)
    acquired: list[claim_state.ClaimRow | None] = []

    def claim_during_post() -> None:
        store.try_acquire(REPO, ISSUE, agent="operator", session="replacement")
        acquired.append(store.read(REPO, ISSUE))

    post = _mutate_during_post(monkeypatch, claim_during_post)
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)

    post.assert_called_once()
    assert acquired[0] is not None and store.read(REPO, ISSUE) == acquired[0]
    assert store.get_job_lease(REPO, ISSUE) == row


@pytest.mark.parametrize("ttl", [1, 10800], ids=["expires-during-post", "extended"])
def test_heartbeat_preserves_same_token_issue_renewal(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, ttl: int
) -> None:
    row = seed(store, 60, tokened=True)

    def renew_issue() -> None:
        renewal = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, reserve_ttl_s=ttl)
        assert renewal.renewed and renewal.token == row.lease_token
        Clock.current = NOW + timedelta(seconds=1)

    post = _mutate_during_post(monkeypatch, renew_issue)
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)

    post.assert_called_once()
    claim = store.read(REPO, ISSUE)
    assert claim is not None and claim.token == row.lease_token and claim.expires_at == NOW.timestamp() + ttl
    assert store.get_job_lease(REPO, ISSUE) == row


def test_heartbeat_row_renewed_during_post_is_not_overwritten(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = seed(store, 3600)
    renewed = replace(row, expires_at=row.expires_at + 7200)
    _mutate_during_post(monkeypatch, lambda: store.put_job_lease(renewed))
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    assert store.get_job_lease(REPO, ISSUE) == renewed


@pytest.mark.parametrize("tokened", [True, False], ids=["tokened", "legacy"])
@pytest.mark.parametrize("change", ["duration", "release-failure"])
def test_same_deadline_does_not_authorize_overwriting_a_changed_job(
    store: claim_state.ClaimStateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tokened: bool, change: str
) -> None:
    row = seed(store, 3600, tokened=tokened)
    claim = store.read(REPO, ISSUE)
    updated = replace(row, ttl_hours=1) if change == "duration" else replace(row, release_failures=1)

    def concurrent_write() -> None:
        other = claim_state.ClaimStateStore(tmp_path / "claims.sqlite3")
        try:
            if change == "duration":
                other.renew_job_lease(row, updated, clock=NOW.timestamp)
            else:
                assert other.count_job_release_failure(row) == 1
        finally:
            other.close()

    post = _mutate_during_post(monkeypatch, concurrent_write)
    with pytest.raises(jobs.StaleFenceError, match="job lease changed"):
        beat(row.fence)

    post.assert_called_once()
    assert store.get_job_lease(REPO, ISSUE) == updated
    assert store.read(REPO, ISSUE) == claim


def test_heartbeat_with_already_expired_renewal_deadline_is_rejected(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = seed(store, 3600)
    _mutate_during_post(monkeypatch, lambda: None, renewed_expires=(NOW - timedelta(seconds=1)).isoformat())
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    assert store.get_job_lease(REPO, ISSUE) == row


@pytest.mark.parametrize("tokened", [True, False], ids=["tokened", "legacy"])
@pytest.mark.parametrize("renewal_seconds", [7200, 30], ids=["original-deadline", "renewal-deadline"])
def test_deadline_passing_during_sqlite_lock_wait_is_fenced(
    store: claim_state.ClaimStateStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tokened: bool,
    renewal_seconds: int,
) -> None:
    """The deadlines are judged once the write lock is held, not when the wait began (#5486)."""
    row = seed(store, 1 if renewal_seconds == 7200 else 3600, tokened=tokened)
    claim = store.read(REPO, ISSUE)
    assert (claim is not None) is tokened

    blocker = sqlite3.connect(tmp_path / "claims.sqlite3", isolation_level=None, check_same_thread=False)
    waiting = threading.Event()

    def release_after_deadline() -> None:
        waiting.wait(timeout=10)
        time.sleep(0.1)  # let the heartbeat block on the held lock
        Clock.current = NOW + timedelta(seconds=60)
        blocker.execute("ROLLBACK")

    releaser = threading.Thread(target=release_after_deadline)

    def hold_write_lock() -> None:
        blocker.execute("BEGIN IMMEDIATE")
        # The clock moves only after the renewal has issued its own BEGIN IMMEDIATE.
        store._db.set_trace_callback(lambda sql: waiting.set() if sql.startswith("BEGIN IMMEDIATE") else None)
        releaser.start()

    renewed_expires = (NOW + timedelta(seconds=renewal_seconds)).isoformat()
    post = _mutate_during_post(monkeypatch, hold_write_lock, renewed_expires=renewed_expires)
    try:
        with pytest.raises(jobs.StaleFenceError, match="expired"):
            beat(row.fence)
    finally:
        store._db.set_trace_callback(None)
        waiting.set()
        if releaser.ident is not None:
            releaser.join(timeout=10)
        blocker.close()

    post.assert_called_once()
    assert store.get_job_lease(REPO, ISSUE) == row
    assert store.read(REPO, ISSUE) == claim
