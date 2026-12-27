"""Late heartbeats must not revive an expired job lease, even with stale RM evidence."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Self
from unittest.mock import Mock

import pytest
from coordination import claim_state, claims, job_board_lease, jobs
from coordination.job_board_rows import JobLeaseRow

NOW = datetime(2026, 11, 22, tzinfo=UTC)
REPO, ISSUE, AGENT, SESSION = "Runner_Dashboard", 4598, "codex", "epoch-one"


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
    monkeypatch.setattr(time, "time", lambda: Clock.current.timestamp())
    yield database
    database.close()


def seed(store: claim_state.ClaimStateStore, seconds_remaining: float, *, tokened: bool = False) -> JobLeaseRow:
    fence = store.mint_fence(REPO, ISSUE)
    row = JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, NOW.timestamp() + seconds_remaining, 2)
    if tokened:
        claim = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
        row = replace(row, lease_token=claim.token)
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


@pytest.mark.parametrize(
    ("agent", "session", "fence"), [("claude", SESSION, 1), (AGENT, "epoch-two", 1), (AGENT, SESSION, 99)]
)
def test_durable_owner_must_match_even_when_remote_claim_is_stale(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, agent: str, session: str, fence: int
) -> None:
    row = seed(store, 60)
    replacement = replace(row, agent=agent, session=session, fence=fence)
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


@pytest.mark.parametrize("tokened", [False, True], ids=["legacy", "tokened"])
@pytest.mark.parametrize("change", ["expiry", "forgotten", "renewed", "new_fence", "dead_reply"])
def test_heartbeat_reply_must_still_match_live_job_at_write(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, tokened: bool, change: str
) -> None:
    row = seed(store, 1, tokened=tokened)
    _, post = remote_claim(monkeypatch)
    expected = row
    if change == "renewed":
        expected = replace(row, expires_at=(NOW + timedelta(hours=3)).timestamp())

    def cross_deadline(sql: str) -> None:
        if sql == "BEGIN IMMEDIATE":
            Clock.current = NOW + timedelta(seconds=1)

    def reply(*args: object, **kwargs: object) -> dict[str, object]:
        if change == "expiry":
            # Still live when the remote call returns. The writer lock costs the last second.
            store._db.set_trace_callback(cross_deadline)
        elif change == "forgotten":
            assert store.forget_job_lease(row)
        elif change == "renewed":
            store.put_job_lease(expected)
        elif change == "new_fence":
            store.mint_fence(REPO, ISSUE)
        deadline = NOW if change == "dead_reply" else NOW + timedelta(hours=2)
        return {"result": {"expires_at": deadline.isoformat()}}

    post.side_effect = reply
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    post.assert_called_once()
    assert store.get_job_lease(REPO, ISSUE) == (None if change == "forgotten" else expected)
    claim_row = store.read(REPO, ISSUE)
    if tokened:
        assert claim_row is not None and claim_row.expires_at == expected.expires_at
    else:
        assert claim_row is None


@pytest.mark.parametrize("tokened", [False, True], ids=["legacy-now-claimed", "issue-expired"])
def test_issue_ownership_can_change_while_heartbeat_is_in_flight(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, tokened: bool
) -> None:
    row = seed(store, 60, tokened=tokened)
    _, post = remote_claim(monkeypatch)

    def reply(*args: object, **kwargs: object) -> dict[str, object]:
        assert store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, reserve_ttl_s=1).acquired
        if tokened:
            Clock.current = NOW + timedelta(seconds=1)
        return {"result": {"expires_at": (NOW + timedelta(hours=2)).isoformat()}}

    post.side_effect = reply
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    post.assert_called_once()
    assert store.get_job_lease(REPO, ISSUE) == row
    current = store.read(REPO, ISSUE)
    assert current is not None and current.expires_at == NOW.timestamp() + 1


@pytest.mark.parametrize("elapsed", [0, 1], ids=["live", "expired"])
def test_heartbeat_respects_derived_issue_deadline(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, elapsed: int
) -> None:
    row = seed(store, 60, tokened=True)
    # Migrated claims with no explicit deadline expire at updated_at + reservation TTL.
    monkeypatch.setattr(claim_state, "cas_reserve_ttl_seconds", lambda: 1.0)
    store._db.execute("UPDATE issue_claims SET expires_at = NULL")
    before = store.read(REPO, ISSUE)
    assert before is not None and before.expires_at == NOW.timestamp() + 1
    _, post = remote_claim(monkeypatch)

    def reply(*args: object, **kwargs: object) -> dict[str, object]:
        Clock.current = NOW + timedelta(seconds=elapsed)
        return {"result": {"expires_at": (NOW + timedelta(hours=2)).isoformat()}}

    post.side_effect = reply
    if elapsed:
        with pytest.raises(jobs.StaleFenceError):
            beat(row.fence)
        assert store.get_job_lease(REPO, ISSUE) == row
        assert store.read(REPO, ISSUE) == before
    else:
        assert beat(row.fence)["heartbeated"] is True
        assert store.read(REPO, ISSUE) == replace(before, expires_at=(NOW + timedelta(hours=2)).timestamp())
    post.assert_called_once()


@pytest.mark.parametrize("during_lookup", [False, True], ids=["before-lookup", "during-lookup"])
def test_expired_issue_stops_remote_heartbeat_but_allows_settlement(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, during_lookup: bool
) -> None:
    row = seed(store, 60, tokened=True)
    # The same holder can shorten the issue reservation without changing the job deadline.
    renewed = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, reserve_ttl_s=1)
    assert renewed.renewed and renewed.token == row.lease_token
    before = store.read(REPO, ISSUE)
    check, post = remote_claim(monkeypatch)

    def expire_issue(*args: object) -> dict[str, object]:
        Clock.current = NOW + timedelta(seconds=1)
        return dict(check.return_value)

    if during_lookup:
        check.side_effect = expire_issue
    else:
        expire_issue()

    with pytest.raises(jobs.StaleFenceError, match="expired"):
        beat(row.fence)
    post.assert_not_called()
    assert check.call_count == int(during_lookup)
    assert store.get_job_lease(REPO, ISSUE) == row
    assert store.read(REPO, ISSUE) == before

    # Release uses the same verification path without permission to renew.
    verified, _ = job_board_lease.verified_job_lease(REPO, ISSUE, agent=AGENT, session=SESSION, fence=row.fence)
    assert verified.job == row


@pytest.mark.parametrize("during_lookup", [True, False], ids=["lookup", "post"])
@pytest.mark.parametrize("renewed", ["job", "issue"])
def test_delayed_heartbeat_preserves_same_holder_renewal(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, during_lookup: bool, renewed: str
) -> None:
    row = seed(store, 60, tokened=True)
    check, post = remote_claim(monkeypatch)
    deadline = NOW.timestamp() + 3 * 3600
    expected = replace(row, expires_at=deadline) if renewed == "job" else row
    remote = check if during_lookup else post

    def renew(*args: object, **kwargs: object) -> dict[str, object]:
        if renewed == "job":
            store.put_job_lease(expected)
        else:
            result = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, reserve_ttl_s=3 * 3600)
            assert result.renewed and result.token == row.lease_token
        return dict(remote.return_value)

    remote.side_effect = renew
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)

    assert post.call_count == int(not during_lookup)
    assert store.get_job_lease(REPO, ISSUE) == expected
    claim = store.read(REPO, ISSUE)
    assert claim is not None and claim.expires_at == deadline


@pytest.mark.parametrize("prior_release", [False, True], ids=["absent", "released"])
@pytest.mark.parametrize("turnover", ["lookup", "post", "none"])
def test_legacy_heartbeat_detects_an_intervening_closed_issue_epoch(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, prior_release: bool, turnover: str
) -> None:
    def cycle_issue() -> None:
        claim = store.try_acquire(REPO, ISSUE, agent="other", session="other-session")
        assert claim.acquired
        assert store.release(REPO, ISSUE, agent="other", session="other-session", token=claim.token)

    if prior_release:
        cycle_issue()
    row = seed(store, 60)
    check, post = remote_claim(monkeypatch)
    if turnover == "none":
        assert beat(row.fence)["heartbeated"] is True
        assert store.read(REPO, ISSUE) is None
        return

    remote = check if turnover == "lookup" else post

    def reply(*args: object, **kwargs: object) -> dict[str, object]:
        cycle_issue()
        return dict(remote.return_value)

    remote.side_effect = reply
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    assert post.call_count == int(turnover == "post")
    assert store.get_job_lease(REPO, ISSUE) == row
    assert store.read(REPO, ISSUE) is None


@pytest.mark.parametrize("during_lookup", [True, False], ids=["lookup", "post"])
def test_replaced_issue_epoch_rejects_heartbeat_as_stale_fence(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, during_lookup: bool
) -> None:
    """Even a successor with an identical holder and deadline invalidates the verified job fence."""
    row = seed(store, 60, tokened=True)
    check, post = remote_claim(monkeypatch)
    remote = check if during_lookup else post

    def replace_issue(*args: object, **kwargs: object) -> dict[str, object]:
        assert row.lease_token is not None
        assert store.release(REPO, ISSUE, agent=AGENT, session=SESSION, token=row.lease_token)
        successor = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, reserve_ttl_s=60)
        assert successor.acquired and successor.token > row.lease_token
        return dict(remote.return_value)

    remote.side_effect = replace_issue
    with pytest.raises(jobs.StaleFenceError):
        beat(row.fence)
    assert post.call_count == int(not during_lookup)
    assert store.get_job_lease(REPO, ISSUE) == row
    current = store.read(REPO, ISSUE)
    assert current is not None and current.token != row.lease_token and current.expires_at == row.expires_at


@pytest.mark.parametrize(
    ("tokened", "expires"),
    [(False, "job"), (False, "reply"), (True, "job"), (True, "reply"), (True, "issue")],
)
def test_heartbeat_rolls_back_if_deadline_passes_during_sql_write(
    store: claim_state.ClaimStateStore, monkeypatch: pytest.MonkeyPatch, tokened: bool, expires: str
) -> None:
    """A slow job insert can consume the last second after the issue row has been updated."""
    row = seed(store, 1 if expires == "job" else 60, tokened=tokened)
    if expires == "issue":
        assert store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, reserve_ttl_s=1).renewed
    before = store.read(REPO, ISSUE)
    _, post = remote_claim(monkeypatch)
    boundary = NOW + timedelta(seconds=1)
    if expires == "reply":
        post.return_value = {"result": {"expires_at": boundary.isoformat()}}

    def finish_write() -> None:
        Clock.current = boundary

    store._db.create_function("finish_write", 0, finish_write)
    store._db.execute("CREATE TEMP TRIGGER slow_write AFTER INSERT ON job_leases BEGIN SELECT finish_write(); END")
    with pytest.raises(jobs.StaleFenceError, match="expired"):
        beat(row.fence)

    assert Clock.current == boundary
    post.assert_called_once()
    assert not store._db.in_transaction
    assert store.get_job_lease(REPO, ISSUE) == row
    assert store.read(REPO, ISSUE) == before
