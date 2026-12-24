"""Single shared lease table for lane claims (#5278).

One persistent row per ``(repo, scope)`` with a monotonic epoch, an
append-only claim log, atomic upsert minting and expiry derived on read.
Pinned here, in the order the issue names them: two hosts racing for one PR
under one holder string produce exactly one claim; an expired lease is
reclaimed only by minting the next epoch (both the abandonment and the mint
land in the log); a stale read cannot double-claim, and a superseded
generation's late token can neither renew nor free the live lease. Existing
(#3931/#5279) semantics stay pinned in ``tests/test_path_lease_store.py`` and
``tests/coordination/test_path_lease_atomicity_5278.py``.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from path_lease_store import LeaseConflictError, PathLeaseStore

_REPO = "Runner_Dashboard"
_SCOPE = "pr:5278"
_BAD_EPOCHS = [True, False, 1.5, float("nan"), float("inf"), "2", -1, object()]
_BAD_RUN_IDS = ["", "   ", 7, object()]


@pytest.fixture()
def store(tmp_path: Path) -> PathLeaseStore:
    return PathLeaseStore(tmp_path / "path_leases.db")


def _events(store: PathLeaseStore, outcome: str = "accepted") -> list[dict[str, object]]:
    return [entry for entry in store.claim_log(_REPO, _SCOPE) if entry["outcome"] == outcome]


def test_two_lanes_of_one_holder_cannot_both_claim_a_live_lease(store: PathLeaseStore) -> None:
    """Same holder string, different run: exactly one claim; the live row is untouched."""
    first = store.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=600, run_id="lane-a")
    with pytest.raises(LeaseConflictError) as excinfo:
        store.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=600, run_id="lane-b")
    assert "held" in str(excinfo.value)

    held = store.check(_REPO, _SCOPE)
    assert held is not None and held.lease_id == first.lease_id and held.epoch == first.epoch
    rejections = _events(store, "rejected")
    assert [entry["event"] for entry in rejections] == ["held"]


@pytest.mark.parametrize(("held_run", "other_run"), [(None, "lane-b"), ("lane-a", None)])
def test_run_identity_must_match_exactly_on_a_live_lease(
    store: PathLeaseStore, held_run: str | None, other_run: str | None
) -> None:
    """A missing ``run_id`` is its own identity: it is neither adopted nor a wildcard."""
    first = store.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=600, run_id=held_run)
    with pytest.raises(LeaseConflictError, match="held"):
        store.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=3600, run_id=other_run)

    assert store.check(_REPO, _SCOPE) == first
    assert [entry["event"] for entry in _events(store, "rejected")] == ["held"]


def test_same_run_reacquire_stays_idempotent(store: PathLeaseStore) -> None:
    """The holder's own retry with its identity renews instead of conflicting."""
    first = store.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=60, run_id="lane-a")
    second = store.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=3600, run_id="lane-a")
    assert second.lease_id == first.lease_id
    assert second.epoch == first.epoch
    assert second.expires_at > first.expires_at
    assert [entry["event"] for entry in _events(store)] == ["minted", "renewed"]


def test_expired_lease_reclaim_mints_the_next_epoch_and_logs_it(store: PathLeaseStore) -> None:
    """Reclaim is a mint at ``epoch + 1`` that records the abandoned generation."""
    stale = store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=0.01)
    assert stale.epoch == 1
    time.sleep(0.05)

    reclaimed = store.acquire(_REPO, _SCOPE, "host-b", ttl_seconds=600)
    assert reclaimed.epoch == 2
    assert reclaimed.lease_id != stale.lease_id

    mints = [entry for entry in _events(store) if entry["event"] in ("minted", "reclaimed")]
    assert [entry["epoch"] for entry in mints] == [1, 2]
    assert mints[1]["reason"] == "expired"
    assert mints[1]["abandoned_lease_id"] == stale.lease_id


def test_release_then_reclaim_never_rewinds_the_epoch(store: PathLeaseStore) -> None:
    """Falsifier: release must not delete the row or restart numbering at epoch 1."""
    first = store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=600)
    store.release(first.lease_id, "host-a")
    second = store.acquire(_REPO, _SCOPE, "host-b", ttl_seconds=600)
    assert second.epoch == 2

    with pytest.raises(LeaseConflictError):
        store.release(first.lease_id, "host-a")
    held = store.check(_REPO, _SCOPE)
    assert held is not None and held.lease_id == second.lease_id


def test_stale_read_cannot_double_claim(store: PathLeaseStore) -> None:
    """A mint presenting an ``expect_epoch`` other than the row's is rejected unchanged."""
    live = store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=600)
    with pytest.raises(LeaseConflictError) as excinfo:
        store.acquire(_REPO, _SCOPE, "host-b", ttl_seconds=600, expect_epoch=live.epoch - 1)
    assert "stale_read" in str(excinfo.value)
    held = store.check(_REPO, _SCOPE)
    assert held is not None and held.owner == "host-a"
    assert [entry["event"] for entry in _events(store, "rejected")] == ["stale_read"]

    # The same caller, reading the current epoch, is admitted (and then loses to
    # the live-holder rule, which is a different, honest rejection).
    with pytest.raises(LeaseConflictError):
        store.acquire(_REPO, _SCOPE, "host-b", ttl_seconds=600, expect_epoch=live.epoch)


def test_stale_read_after_reclaim_cas_follows_the_row_epoch(store: PathLeaseStore) -> None:
    """``expect_epoch`` matches the row's epoch even when the lease is expired."""
    store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=0.01)
    time.sleep(0.05)
    reclaimed = store.acquire(_REPO, _SCOPE, "host-b", ttl_seconds=600, expect_epoch=1)
    assert reclaimed.epoch == 2
    assert store.check(_REPO, _SCOPE).owner == "host-b"


def test_late_token_after_expiry_cannot_renew_or_free(store: PathLeaseStore) -> None:
    """A superseded generation's renew and release are both refused; the live row stands."""
    stale = store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=0.01)
    time.sleep(0.05)
    live = store.acquire(_REPO, _SCOPE, "host-b", ttl_seconds=600)

    with pytest.raises(LeaseConflictError):
        store.renew(stale.lease_id, "host-a", ttl_seconds=600)
    with pytest.raises(LeaseConflictError):
        store.release(stale.lease_id, "host-a")
    held = store.check(_REPO, _SCOPE)
    assert held is not None and held.lease_id == live.lease_id


def test_read_never_deletes_claim_history(store: PathLeaseStore) -> None:
    """Expiry is derived: prune/check leave the row and its log intact."""
    store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=0.01)
    time.sleep(0.05)
    assert store.check(_REPO, _SCOPE) is None
    assert store.read_all() == []
    store.prune_expired()
    assert store.claim_log(_REPO, _SCOPE)  # the accepted mint entry survives any read
    # The key is free but the lineage stands: the next claim is epoch 2, not 1.
    assert store.acquire(_REPO, _SCOPE, "host-b", ttl_seconds=600).epoch == 2


@pytest.mark.parametrize("bad_epoch", _BAD_EPOCHS)
def test_invalid_expect_epoch_is_refused_before_any_write(store: PathLeaseStore, bad_epoch: object) -> None:
    with pytest.raises(ValueError):
        store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=600, expect_epoch=bad_epoch)
    assert store.read_all() == []
    assert store.claim_log(_REPO, _SCOPE) == []


@pytest.mark.parametrize("bad_limit", [True, False, 0, -1, 1.5, float("nan"), float("inf"), "2", 1001])
def test_invalid_claim_log_limit_is_refused(store: PathLeaseStore, bad_limit: object) -> None:
    store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=600)
    with pytest.raises(ValueError):
        store.claim_log(_REPO, _SCOPE, limit=bad_limit)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_run", _BAD_RUN_IDS)
def test_invalid_run_id_is_refused_before_any_write(store: PathLeaseStore, bad_run: object) -> None:
    with pytest.raises(ValueError):
        store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=600, run_id=bad_run)
    assert store.read_all() == []
    assert store.claim_log(_REPO, _SCOPE) == []


# -- DbC: identity fields are the claim key; blank/wrong-type must write nothing --

_BAD_TEXT = ["", "   ", None, True, 7, float("nan"), object()]


@pytest.mark.parametrize("field", ["repo", "scope", "owner"])
@pytest.mark.parametrize("bad_value", _BAD_TEXT)
def test_invalid_identity_field_is_refused_before_any_write(
    store: PathLeaseStore, field: str, bad_value: object
) -> None:
    kwargs: dict[str, object] = {"repo": _REPO, "scope": _SCOPE, "owner": "host-a"}
    kwargs[field] = bad_value
    with pytest.raises(ValueError):
        store.acquire(kwargs["repo"], kwargs["scope"], kwargs["owner"], ttl_seconds=600)  # type: ignore[arg-type]
    assert store.read_all() == []
    assert store.claim_log(_REPO, _SCOPE) == []


@pytest.mark.parametrize("bad_value", _BAD_TEXT)
def test_invalid_key_on_reads_is_refused(store: PathLeaseStore, bad_value: object) -> None:
    with pytest.raises(ValueError):
        store.check(bad_value, _SCOPE)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.check(_REPO, bad_value)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.claim_log(bad_value, _SCOPE)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.claim_log(_REPO, bad_value)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_value", _BAD_TEXT)
def test_invalid_lease_id_or_owner_on_mutations_is_refused(store: PathLeaseStore, bad_value: object) -> None:
    lease = store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=600)
    with pytest.raises(ValueError):
        store.renew(bad_value, "host-a", ttl_seconds=600)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.renew(lease.lease_id, bad_value, ttl_seconds=600)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.release(bad_value, "host-a")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.release(lease.lease_id, bad_value)  # type: ignore[arg-type]
    # The live lease is untouched and no forged decision reached the log.
    assert store.check(_REPO, _SCOPE) == lease
    assert [entry["event"] for entry in _events(store)] == ["minted"]
    assert _events(store, "rejected") == []


def test_huge_int_ttl_is_refused_as_value_error_before_any_write(store: PathLeaseStore) -> None:
    # math.isfinite(10**400) raises OverflowError, not False; the contract
    # promises ValueError (which HTTP maps to 422), never a bare OverflowError.
    with pytest.raises(ValueError):
        store.acquire(_REPO, _SCOPE, "host-a", ttl_seconds=10**400)  # type: ignore[arg-type]
    assert store.read_all() == []
    assert store.claim_log(_REPO, _SCOPE) == []


def test_two_hosts_interleave_without_double_claim(tmp_path: Path) -> None:
    """Two store instances (hosts) over one table: epochs rise by one, one live holder."""
    db = tmp_path / "shared.db"
    host_a = PathLeaseStore(db)
    host_b = PathLeaseStore(db)

    lease_a = host_a.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=0.01, run_id="run-a1")
    time.sleep(0.05)
    lease_b = host_b.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=0.01, run_id="run-b1")
    time.sleep(0.05)
    lease_a2 = host_a.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=600, run_id="run-a2")
    with pytest.raises(LeaseConflictError):
        host_b.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=600, run_id="run-b2")
    host_a.release(lease_a2.lease_id, "cursor")
    lease_b2 = host_b.acquire(_REPO, _SCOPE, "cursor", ttl_seconds=600, run_id="run-b2")

    mints = [entry for entry in _events(host_b) if entry["event"] in ("minted", "reclaimed")]
    assert [entry["epoch"] for entry in mints] == [1, 2, 3, 4]
    assert lease_a.epoch == 1 and lease_b.epoch == 2 and lease_a2.epoch == 3 and lease_b2.epoch == 4
    mint_ids = {entry["lease_id"] for entry in mints}
    assert mint_ids == {lease_a.lease_id, lease_b.lease_id, lease_a2.lease_id, lease_b2.lease_id}
    held = host_a.check(_REPO, _SCOPE)
    assert held is not None and held.lease_id == lease_b2.lease_id
    epochs = [int(entry["epoch"]) for entry in host_a.claim_log(_REPO, _SCOPE) if entry["outcome"] == "accepted"]
    assert epochs == sorted(epochs)
    host_a.close()
    host_b.close()


def test_legacy_rows_migrate_to_the_epoch_lineage(tmp_path: Path) -> None:
    """Pre-#5278 databases (no epoch/run_id/state columns) keep working and never restart at 1."""
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE path_leases (lease_id TEXT PRIMARY KEY, repo TEXT NOT NULL, scope TEXT NOT NULL,"
            " owner TEXT NOT NULL, acquired_at REAL NOT NULL, expires_at REAL NOT NULL, UNIQUE (repo, scope))"
        )
        db.execute(
            "INSERT INTO path_leases VALUES ('legacy-1', ?, ?, 'host-a', ?, ?)",
            (_REPO, _SCOPE, time.time() - 10, time.time() + 3600),
        )
    store = PathLeaseStore(path)
    held = store.check(_REPO, _SCOPE)
    assert held is not None and held.lease_id == "legacy-1" and held.epoch == 1
    assert store.renew("legacy-1", "host-a", ttl_seconds=3600).epoch == 1

    store.release("legacy-1", "host-a")
    assert store.acquire(_REPO, _SCOPE, "host-b", ttl_seconds=600).epoch == 2
    store.close()
