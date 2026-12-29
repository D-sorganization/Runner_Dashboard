"""Atomicity and TTL contract of the shared path-lease table (issue #5278).

Exactly one live holder per lane under a real process race, and no lease that
is born dead.
"""

from __future__ import annotations

import math
import multiprocessing as mp
from pathlib import Path
from types import SimpleNamespace

import path_lease_store
import pytest
from path_lease_store import LeaseConflictError, PathLeaseStore

_REPO = "D-sorganization/Repo"
_RACE_HOLDERS = 8
_RACE_ROUNDS = 3
_BAD_TTLS = [0.0, -5.0, True, float("nan"), float("inf"), None, "not-a-number"]


def _race_for_one_lease(db_path: str, scope: str, holder: str, start: object, results: object) -> None:
    """Take the same lane in a separate process once every process is released."""
    store = PathLeaseStore(Path(db_path))
    start.wait(timeout=60)  # type: ignore[attr-defined]
    outcome: object
    try:
        store.acquire(_REPO, scope, holder, ttl_seconds=600)
        outcome = True
    except LeaseConflictError:
        outcome = False
    except Exception as exc:  # noqa: BLE001 - a lock-mode defect must surface as a failed assert
        outcome = f"error:{type(exc).__name__}: {exc}"
    results.put((holder, outcome))  # type: ignore[attr-defined]


@pytest.fixture()
def store(tmp_path: Path) -> PathLeaseStore:
    return PathLeaseStore(tmp_path / "leases.db")


@pytest.mark.requires_posix
@pytest.mark.skipif("fork" not in mp.get_all_start_methods(), reason="a real process race needs fork")
def test_processes_racing_for_one_lane_produce_exactly_one_winner(store: PathLeaseStore, tmp_path: Path) -> None:
    """N processes, one lane, one winner: ``BEGIN IMMEDIATE`` locks before the read."""
    db_path = str(tmp_path / "leases.db")
    context = mp.get_context("fork")
    for round_index in range(_RACE_ROUNDS):
        scope = f"pr:{round_index}"
        start = context.Barrier(_RACE_HOLDERS)
        results = context.Queue()
        holders = [f"host-{index}" for index in range(_RACE_HOLDERS)]
        workers = [
            context.Process(target=_race_for_one_lease, args=(db_path, scope, holder, start, results))
            for holder in holders
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=120)
        assert not any(worker.is_alive() for worker in workers), "claim worker hung"

        outcomes = [results.get(timeout=30) for _ in holders]
        winners = sorted(holder for holder, won in outcomes if won is True)
        errors = [outcome for _, outcome in outcomes if isinstance(outcome, str)]
        assert not errors, f"acquire raised under race: {errors}"
        assert len(winners) == 1, f"round {round_index}: {len(winners)} winners ({winners}) - not atomic"
        lease = store.check(_REPO, scope)
        assert lease is not None
        assert lease.owner == winners[0]


@pytest.mark.parametrize("bad_ttl", _BAD_TTLS)
def test_acquire_refuses_a_ttl_that_cannot_hold_a_lane(store: PathLeaseStore, bad_ttl: object) -> None:
    with pytest.raises(ValueError):
        store.acquire(_REPO, "pr:1", "host-a", ttl_seconds=bad_ttl)  # type: ignore[arg-type]

    assert store.read_all() == []


@pytest.mark.parametrize("bad_ttl", _BAD_TTLS)
def test_refused_ttl_leaves_the_live_lease_untouched(store: PathLeaseStore, bad_ttl: object) -> None:
    lease = store.acquire(_REPO, "pr:1", "host-a", ttl_seconds=600)

    with pytest.raises(ValueError):
        store.acquire(_REPO, "pr:1", "host-a", ttl_seconds=bad_ttl)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.renew(lease.lease_id, "host-a", ttl_seconds=bad_ttl)  # type: ignore[arg-type]

    assert store.check(_REPO, "pr:1") == lease


@pytest.mark.parametrize("operation", ["mint", "reclaim", "reacquire", "renew"])
def test_ttl_must_advance_the_lease_clock(
    store: PathLeaseStore, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """A positive duration can still leave the deadline equal to the decision time."""
    now = 1_800_000_000.0
    monkeypatch.setattr(path_lease_store, "time", SimpleNamespace(time=lambda: now))
    key = (_REPO, "pr:1")
    if operation != "mint":
        original = store.acquire(*key, "host-a", ttl_seconds=600)
        if operation == "reclaim":
            store.release(original.lease_id, "host-a")

    before = store.check(*key)
    history = store.claim_log(*key)
    tick = math.ulp(now)
    with pytest.raises(ValueError, match="ttl_seconds"):
        if operation == "renew":
            assert before is not None
            store.renew(before.lease_id, "host-a", ttl_seconds=tick / 4)
        else:
            store.acquire(*key, "host-a", ttl_seconds=tick / 4)

    assert store.check(*key) == before
    assert store.claim_log(*key) == history
    valid = store.acquire(*key, "host-a", ttl_seconds=tick)
    assert valid.expires_at == now + tick
    assert valid.epoch == (2 if operation == "reclaim" else 1)


@pytest.mark.parametrize("action", ["first", "same_owner", "other_owner", "renew"])
def test_path_lease_expiring_during_history_read(
    store: PathLeaseStore, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    now = 100.0
    monkeypatch.setattr(path_lease_store, "time", SimpleNamespace(time=lambda: now))
    key = (_REPO, "pr:5604")
    previous = None if action == "first" else store.acquire(*key, "a", 60)
    now = 159.0

    def delay(sql: str) -> None:
        nonlocal now
        if sql.startswith("SELECT") and "FROM path_lease_log" in sql:
            now = 160.0

    store._db.set_trace_callback(delay)
    try:
        if action == "renew":
            assert previous is not None
            with pytest.raises(LeaseConflictError):
                store.renew(previous.lease_id, "a", 60)
            assert store.check(*key) is None
            assert store.claim_log(*key)[-1]["reason"] == "lease_expired"
        else:
            lease = store.acquire(*key, "b" if action == "other_owner" else "a", 60)
            assert lease.acquired_at == 160.0 and lease.expires_at == 220.0
            if previous is not None:
                assert lease.epoch == 2 and lease.lease_id != previous.lease_id
    finally:
        store._db.set_trace_callback(None)


def test_unrepresentable_ttl_is_rejected_even_for_a_replaced_id(store: PathLeaseStore) -> None:
    key = (_REPO, "pr:5604")
    first = store.acquire(*key, "a", 60)
    store.release(first.lease_id, "a")
    store.acquire(*key, "b", 60)
    before = store.claim_log(*key)
    with pytest.raises(ValueError, match="ttl_seconds"):
        store.renew(first.lease_id, "a", 1e31)
    assert store.claim_log(*key) == before
