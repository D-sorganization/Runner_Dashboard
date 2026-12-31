"""Token-bound job claims must still be live when SQLite admits the write (#5502)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from coordination.claim_state import ClaimStateStore, InvalidLeaseTokenError
from coordination.job_board_rows import JobLeaseRow, StaleFenceError

REPO, ISSUE, AGENT, SESSION = "Tools", 5502, "codex", "claim-5502"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ClaimStateStore]:
    database = ClaimStateStore(tmp_path / "claims.db")
    try:
        yield database
    finally:
        database.close()


@pytest.mark.parametrize("stage", ["fence", "reservation", "job"])
@pytest.mark.parametrize("late_by", [0, 1])
def test_deadline_crossed_at_write_admission(
    store: ClaimStateStore, monkeypatch: pytest.MonkeyPatch, stage: str, late_by: int
) -> None:
    now = 1_800_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    token = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, reserve_ttl_s=60).token
    original = store.read(REPO, ISSUE)
    fence = 0 if stage == "fence" else store.mint_fence(REPO, ISSUE, lease_token=token)
    row = JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, now + (30 if stage == "job" else 120), 1, lease_token=token)

    def advance_at_begin(statement: str) -> None:
        nonlocal now
        if statement == "BEGIN IMMEDIATE":
            now += (30 if stage == "job" else 60) + late_by

    store._db.set_trace_callback(advance_at_begin)
    with pytest.raises(StaleFenceError):
        if stage == "fence":
            store.mint_fence(REPO, ISSUE, lease_token=token)
        else:
            store.put_job_lease(row)

    assert store.current_fence(REPO, ISSUE) == fence
    assert store.read(REPO, ISSUE) == original
    assert store.get_job_lease(REPO, ISSUE) is None


def test_live_reservation_can_publish_a_longer_job(store: ClaimStateStore) -> None:
    token = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, reserve_ttl_s=60).token
    fence = store.mint_fence(REPO, ISSUE, lease_token=token)
    row = JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, time.time() + 3600, 1, lease_token=token)
    store.put_job_lease(row)
    assert store.get_job_lease(REPO, ISSUE) == row
    claim = store.read(REPO, ISSUE)
    assert claim is not None and claim.token == token and claim.expires_at == row.expires_at


@pytest.mark.parametrize("stage", ["fence", "publish", "renew"])
def test_restored_issue_row_cannot_authorize_job_writes(store: ClaimStateStore, stage: str) -> None:
    token = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).token
    fence = 0 if stage == "fence" else store.mint_fence(REPO, ISSUE, lease_token=token)
    row = JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, time.time() + 120, 1, lease_token=token)
    if stage == "renew":
        store.put_job_lease(row)
    assert store.force_release(REPO, ISSUE, actor="hub") == token
    store._execute("UPDATE issue_claims SET state = 'held'")
    original = store._execute("SELECT * FROM issue_claims").fetchone()
    with pytest.raises(InvalidLeaseTokenError, match="history"):
        if stage == "fence":
            store.mint_fence(REPO, ISSUE, lease_token=token)
        elif stage == "publish":
            store.put_job_lease(row)
        else:
            store.renew_job_lease(row, replace(row, expires_at=row.expires_at + 60), clock=time.time)
    assert store.current_fence(REPO, ISSUE) == fence
    assert store.get_job_lease(REPO, ISSUE) == (row if stage == "renew" else None)
    assert store._execute("SELECT * FROM issue_claims").fetchone() == original


@pytest.mark.parametrize("deadline", ["broken", b"broken", float("inf"), 32_535_216_000])
@pytest.mark.parametrize("stage", ["fence", "publish"])
def test_corrupt_reservation_cannot_authorize_a_job(store: ClaimStateStore, deadline: object, stage: str) -> None:
    token = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).token
    fence = 0 if stage == "fence" else store.mint_fence(REPO, ISSUE, lease_token=token)
    store._execute("UPDATE issue_claims SET expires_at = ?", (deadline,))
    original = store._execute("SELECT * FROM issue_claims").fetchone()
    with pytest.raises(StaleFenceError):
        if stage == "fence":
            store.mint_fence(REPO, ISSUE, lease_token=token)
        else:
            store.put_job_lease(JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, time.time() + 60, 1, lease_token=token))
    assert store._execute("SELECT * FROM issue_claims").fetchone() == original
    assert store.current_fence(REPO, ISSUE) == fence
    assert store.get_job_lease(REPO, ISSUE) is None
    assert not store._db.in_transaction


@pytest.mark.parametrize("renew", [False, True])
def test_tokened_job_cannot_write_an_unreadable_claim_deadline(store: ClaimStateStore, renew: bool) -> None:
    token = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).token
    fence = store.mint_fence(REPO, ISSUE, lease_token=token)
    row = JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, time.time() + 60, 1, lease_token=token)
    if renew:
        store.put_job_lease(row)
    original = store.read(REPO, ISSUE)
    invalid = replace(row, expires_at=32_535_216_000.0)
    with pytest.raises(ValueError, match="expires_at"):
        if renew:
            store.renew_job_lease(row, invalid, clock=time.time)
        else:
            store.put_job_lease(invalid)
    assert store.read(REPO, ISSUE) == original
    assert store.get_job_lease(REPO, ISSUE) == (row if renew else None)
