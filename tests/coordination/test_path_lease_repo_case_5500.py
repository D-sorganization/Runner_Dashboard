"""GitHub repository aliases share a path lease, but path scopes keep their case."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest
from path_lease_store import LeaseConflictError, PathLeaseRecord, PathLeaseStore

_REPO = "Team/Widget"
_SCOPE = "src/Widget.py"


def test_two_connections_cannot_mint_for_different_repo_spellings(tmp_path: Path) -> None:
    barrier = Barrier(2)
    db = tmp_path / "leases.db"

    def claim(repo: str) -> PathLeaseRecord | None:
        with closing(PathLeaseStore(db)) as store:
            barrier.wait(timeout=10)
            try:
                return store.acquire(repo, _SCOPE, f"worker-{repo}", 60, expect_epoch=0)
            except LeaseConflictError:
                return None

    with closing(PathLeaseStore(db)) as store, ThreadPoolExecutor(max_workers=2) as pool:
        winners = [r for r in pool.map(claim, [_REPO, _REPO.lower()]) if r is not None]
        assert len(winners) == 1
        assert store.read_all() == winners
        assert store.check(_REPO.upper(), _SCOPE) == winners[0]
        history = store.claim_log(_REPO.upper(), _SCOPE)
        assert [(e["event"], e["epoch"]) for e in history] == [("minted", 1), ("stale_read", 1)]


def test_reopen_renew_and_reclaim_preserve_original_repo_and_exact_scope(tmp_path: Path) -> None:
    db = tmp_path / "leases.db"
    with closing(PathLeaseStore(db)) as store:
        first = store.acquire(_REPO, _SCOPE, "a", 60, run_id="r1")
    with closing(PathLeaseStore(db)) as store:
        renewed = store.acquire(_REPO.lower(), _SCOPE, "a", 120, run_id="r1")
        assert (renewed.repo, renewed.lease_id, renewed.epoch) == (_REPO, first.lease_id, 1)
        store.release(first.lease_id, "a")
        second = store.acquire(_REPO.upper(), _SCOPE, "b", 60, expect_epoch=1)
        assert (second.repo, second.epoch) == (_REPO, 2)
        assert second.lease_id != first.lease_id
        assert store.check(_REPO.lower(), _SCOPE) == second
        assert store.acquire(_REPO, _SCOPE.lower(), "c", 60).epoch == 1
        assert store.acquire("Other/Widget", _SCOPE, "d", 60).epoch == 1
        assert [row["event"] for row in store.claim_log(_REPO.lower(), _SCOPE)] == [
            "minted",
            "renewed",
            "released",
            "reclaimed",
        ]


def test_legacy_collisions_block_grants_but_each_token_can_release(tmp_path: Path) -> None:
    with closing(PathLeaseStore(tmp_path / "leases.db")) as store:
        first = store.acquire(_REPO, _SCOPE, "one", 60)
        # Simulate a second writer with the old case-sensitive key.
        store._db.execute(
            "INSERT INTO path_leases (lease_id, repo, scope, owner, acquired_at, expires_at)"
            " VALUES ('legacy', ?, ?, 'two', ?, ?)",
            (_REPO.lower(), _SCOPE, first.acquired_at, first.expires_at),
        )
        before = store.read_all()
        with pytest.raises(LeaseConflictError, match="ambiguous_repo"):
            store.check(_REPO, _SCOPE)
        with pytest.raises(LeaseConflictError, match="ambiguous_repo"):
            store.acquire(_REPO.upper(), _SCOPE, "three", 60)
        with pytest.raises(LeaseConflictError, match="ambiguous_repo"):
            store.renew(first.lease_id, "one", 120)
        assert store.read_all() == before
        assert [e["reason"] for e in store.claim_log(_REPO, _SCOPE) if e["outcome"] == "rejected"] == [
            "ambiguous_repo",
            "ambiguous_repo",
        ]
        store.release(first.lease_id, "one")
        assert [r.owner for r in store.read_all()] == ["two"]
        store.release("legacy", "two")
        with pytest.raises(LeaseConflictError, match="ambiguous_repo"):
            store.acquire(_REPO, _SCOPE, "three", 60)
        assert store.read_all() == []
