"""Initial job claims must not publish over an expired reservation or deadline (#5502)."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from coordination import claim_state, job_board_lease
from coordination.job_board_rows import JobLeaseRow, StaleFenceError

REPO, ISSUE, AGENT, SESSION = "Runner_Dashboard", 5502, "codex", "initial-claim"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[claim_state.ClaimStateStore]:
    database = claim_state.ClaimStateStore(tmp_path / "claims.sqlite3")
    monkeypatch.setattr(claim_state, "get_store", lambda: database)
    yield database
    database.close()


def _acquire(store: claim_state.ClaimStateStore) -> tuple[int, float]:
    acquired = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    claim = store.read(REPO, ISSUE)
    assert acquired.acquired and claim is not None and claim.expires_at is not None
    return acquired.token, claim.expires_at


def _row(fence: int, expires_at: float, token: int) -> JobLeaseRow:
    return JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, expires_at, 1.0, lease_token=token)


@pytest.mark.unit
@pytest.mark.parametrize("offset", [0.0, 20.0], ids=["equality", "expired-20s"])
def test_mint_fence_rejects_expired_reservation_before_minting(
    store: claim_state.ClaimStateStore, offset: float
) -> None:
    token, reservation_expires = _acquire(store)
    with pytest.raises(StaleFenceError, match="expired"):
        store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: reservation_expires + offset)
    assert store.current_fence(REPO, ISSUE) == 0


@pytest.mark.unit
def test_mint_fence_accepts_live_reservation(store: claim_state.ClaimStateStore) -> None:
    token, reservation_expires = _acquire(store)
    assert store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: reservation_expires - 1) == 1


@pytest.mark.unit
@pytest.mark.parametrize("offset", [0.0, -1.0], ids=["deadline-equality", "deadline-past"])
def test_put_job_lease_rejects_expired_proposed_deadline(store: claim_state.ClaimStateStore, offset: float) -> None:
    token, reservation_expires = _acquire(store)
    fence = store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: reservation_expires - 100)
    now = reservation_expires - 50
    row = _row(fence, now + offset, token)
    before = store.read(REPO, ISSUE)
    with pytest.raises(StaleFenceError, match="expired"):
        store.put_job_lease(row, clock=lambda: now)
    assert store.get_job_lease(REPO, ISSUE) is None
    assert store.read(REPO, ISSUE) == before


@pytest.mark.unit
@pytest.mark.parametrize("offset", [0.0, 1.0], ids=["equality", "past"])
def test_put_job_lease_rejects_expired_reservation_without_extending_it(
    store: claim_state.ClaimStateStore, offset: float
) -> None:
    token, reservation_expires = _acquire(store)
    fence = store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: reservation_expires - 100)
    now = reservation_expires + offset
    row = _row(fence, now + 3600, token)
    before = store.read(REPO, ISSUE)
    with pytest.raises(StaleFenceError, match="expired"):
        store.put_job_lease(row, clock=lambda: now)
    assert store.get_job_lease(REPO, ISSUE) is None
    claim = store.read(REPO, ISSUE)
    assert claim == before
    assert claim is not None and claim.expires_at == reservation_expires


@pytest.mark.unit
def test_put_job_lease_publishes_live_claim_and_extends_reservation(store: claim_state.ClaimStateStore) -> None:
    token, reservation_expires = _acquire(store)
    fence = store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: reservation_expires - 100)
    now = reservation_expires - 50
    row = _row(fence, now + 3600, token)
    store.put_job_lease(row, clock=lambda: now)
    assert store.get_job_lease(REPO, ISSUE) == row
    claim = store.read(REPO, ISSUE)
    assert claim is not None and claim.expires_at == row.expires_at and claim.token == token


@pytest.mark.unit
def test_put_job_lease_judges_deadlines_after_lock_wait(store: claim_state.ClaimStateStore, tmp_path: Path) -> None:
    token, reservation_expires = _acquire(store)
    fence = store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: reservation_expires - 100)
    now = [reservation_expires - 50]
    row = _row(fence, now[0] + 3600, token)
    before = store.read(REPO, ISSUE)

    blocker = sqlite3.connect(tmp_path / "claims.sqlite3", isolation_level=None, check_same_thread=False)
    blocker.execute("BEGIN IMMEDIATE")
    waiting = threading.Event()
    store._db.set_trace_callback(lambda sql: waiting.set() if sql.startswith("BEGIN IMMEDIATE") else None)
    outcome: dict[str, Any] = {}

    def publish() -> None:
        try:
            store.put_job_lease(row, clock=lambda: now[0])
        except Exception as exc:  # noqa: BLE001 — captured for the assertion below
            outcome["error"] = exc

    worker = threading.Thread(target=publish)
    worker.start()
    try:
        assert waiting.wait(timeout=10)
        time.sleep(0.1)
        now[0] = reservation_expires  # equality: dead once the lock is held
        blocker.execute("ROLLBACK")
        worker.join(timeout=10)
    finally:
        store._db.set_trace_callback(None)
        if worker.is_alive():
            blocker.execute("ROLLBACK")
            worker.join(timeout=10)
        blocker.close()

    assert not worker.is_alive()
    assert isinstance(outcome.get("error"), StaleFenceError)
    assert "expired" in str(outcome["error"])
    assert store.get_job_lease(REPO, ISSUE) is None
    assert store.read(REPO, ISSUE) == before


@pytest.mark.unit
@pytest.mark.parametrize("bad_clock", [True, float("nan"), float("inf"), "now"], ids=["bool", "nan", "inf", "str"])
def test_initial_claim_rejects_invalid_clock_without_writing(
    store: claim_state.ClaimStateStore, bad_clock: Any
) -> None:
    token, reservation_expires = _acquire(store)
    fence = store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: reservation_expires - 100)
    row = _row(fence, reservation_expires + 3600, token)
    with pytest.raises((TypeError, ValueError)):
        store.put_job_lease(row, clock=lambda: bad_clock)
    assert store.get_job_lease(REPO, ISSUE) is None
    with pytest.raises((TypeError, ValueError)):
        store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: bad_clock)
    assert store.current_fence(REPO, ISSUE) == fence


@pytest.mark.unit
@pytest.mark.parametrize("field", ["expires_at", "ttl_hours"])
def test_put_job_lease_rejects_non_finite_row_fields(store: claim_state.ClaimStateStore, field: str) -> None:
    token, reservation_expires = _acquire(store)
    fence = store.mint_fence(REPO, ISSUE, lease_token=token, clock=lambda: reservation_expires - 100)
    row = replace(_row(fence, reservation_expires + 3600, token), **{field: float("nan")})
    with pytest.raises(ValueError, match="finite"):
        store.put_job_lease(row, clock=lambda: reservation_expires - 50)
    assert store.get_job_lease(REPO, ISSUE) is None


@pytest.mark.unit
def test_remember_lease_refuses_to_publish_over_expired_reservation(store: claim_state.ClaimStateStore) -> None:
    token, reservation_expires = _acquire(store)
    fence = store.mint_fence(REPO, ISSUE, lease_token=token)
    past = datetime.fromtimestamp(time.time() - 20, tz=UTC)
    with store._lock:
        store._db.execute(
            "UPDATE issue_claims SET expires_at = ? WHERE repo = ? AND kind = 'issue' AND issue = ?",
            (past.timestamp(), REPO.casefold(), ISSUE),
        )
        store._db.commit()
    before = store.read(REPO, ISSUE)
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with pytest.raises(StaleFenceError, match="expired"):
        job_board_lease.remember_lease(
            REPO,
            ISSUE,
            agent=AGENT,
            session=SESSION,
            fence=fence,
            ttl_hours=1.0,
            expires_at=future,
            lease_token=token,
        )
    assert store.get_job_lease(REPO, ISSUE) is None
    assert store.read(REPO, ISSUE) == before


@pytest.mark.unit
def test_legacy_put_job_lease_still_tracks_rows_without_a_reservation(store: claim_state.ClaimStateStore) -> None:
    fence = store.mint_fence(REPO, ISSUE)
    row = JobLeaseRow(REPO, ISSUE, AGENT, SESSION, fence, time.time() + 60, 1.0)
    store.put_job_lease(row)
    assert store.get_job_lease(REPO, ISSUE) == row
