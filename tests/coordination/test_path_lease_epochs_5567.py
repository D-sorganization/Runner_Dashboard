"""SQLite affinity must not weaken path lease fencing (#5567)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from coordination.issue_bounds import MAX_SQLITE_INTEGER
from path_lease_store import LeaseConflictError, PathLeaseStore

KEY = ("Runner_Dashboard", "issue:5567")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[PathLeaseStore]:
    with closing(PathLeaseStore(tmp_path / "leases.db")) as leases:
        yield leases


def _snapshot(store: PathLeaseStore) -> tuple[object, ...]:
    assert not store._db.in_transaction
    return (
        store._db.execute("SELECT * FROM path_leases").fetchall(),
        store._db.execute("SELECT * FROM path_lease_log ORDER BY id").fetchall(),
    )


def _corrupt_epoch(store: PathLeaseStore, bad: object) -> None:
    # Reproduce existing databases whose epoch column predates the CHECK.
    store._db.execute("PRAGMA ignore_check_constraints=ON")
    try:
        store._db.execute("UPDATE path_leases SET epoch=?", (bad,))
    finally:
        store._db.execute("PRAGMA ignore_check_constraints=OFF")


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        *(("epoch", value) for value in (0, -1, 1.5, "broken", b"1")),
        *(("expires_at", value) for value in (float("-inf"), float("inf"), "2020-01-01", "", "broken", b"99")),
    ],
)
@pytest.mark.parametrize("op", ["check", "list", "acquire", "cas", "renew", "release", "expired", "released"])
def test_corrupt_generation_cannot_authorize_a_decision(
    store: PathLeaseStore, field: str, bad: object, op: str
) -> None:
    lease = store.acquire(*KEY, "a", 60, expect_epoch=0)
    if op == "released":
        store.release(lease.lease_id, "a")
    elif op == "expired":
        store._db.execute("UPDATE path_leases SET expires_at=0")
    if field == "epoch":
        _corrupt_epoch(store, bad)
    else:
        store._db.execute("UPDATE path_leases SET expires_at=?", (bad,))
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match=f"invalid stored path lease {field}"):
        if op == "check":
            store.check(*KEY)
        elif op == "list":
            store.read_all()
        elif op == "renew":
            store.renew(lease.lease_id, "a", 120)
        elif op == "release":
            store.release(lease.lease_id, "a")
        else:
            owner = "second" if op in ("expired", "released") else "a"
            store.acquire(*KEY, owner, 120, expect_epoch=0 if op == "cas" else None)
    assert _snapshot(store) == before


@pytest.mark.parametrize("bad", [-1, 32_535_216_000])
@pytest.mark.parametrize("field", ["expires_at", "acquired_at"])
def test_nonportable_path_time_cannot_authorize_reclaim(store: PathLeaseStore, field: str, bad: int) -> None:
    store.acquire(*KEY, "a", 60)
    if field == "expires_at":
        store._db.execute("UPDATE path_leases SET expires_at=?", (bad,))
    else:
        store._db.execute("UPDATE path_leases SET acquired_at=?, expires_at=0", (bad,))
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match=field):
        store.check(*KEY)
    with pytest.raises(LeaseConflictError, match=field):
        store.acquire(*KEY, "b", 60)
    assert _snapshot(store) == before


def test_path_deadline_outside_portable_utc_range_never_persists(store: PathLeaseStore) -> None:
    before = _snapshot(store)
    with pytest.raises(ValueError, match="ttl_seconds"):
        store.acquire(*KEY, "a", 32_535_216_000)
    assert _snapshot(store) == before


@pytest.mark.parametrize("expired", [True, False])
def test_last_epoch_can_renew_and_release_but_has_no_successor(store: PathLeaseStore, expired: bool) -> None:
    lease = store.acquire(*KEY, "a", 60)
    store._db.execute("UPDATE path_leases SET epoch=?", (MAX_SQLITE_INTEGER,))
    store._db.execute("UPDATE path_lease_log SET event='reclaimed', epoch=?", (MAX_SQLITE_INTEGER,))
    assert store.renew(lease.lease_id, "a", 120).epoch == MAX_SQLITE_INTEGER
    if expired:
        store._db.execute("UPDATE path_leases SET expires_at=0")
    else:
        store.release(lease.lease_id, "a")
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match="epoch exhausted"):
        store.acquire(*KEY, "b", 60, expect_epoch=MAX_SQLITE_INTEGER)
    assert _snapshot(store) == before


@pytest.mark.parametrize("bad", [None, 1, 2.5, "broken", b"2"])
def test_stale_id_cannot_invent_a_predecessor(store: PathLeaseStore, bad: object) -> None:
    first = store.acquire(*KEY, "a", 60)
    store.release(first.lease_id, "a")
    store.acquire(*KEY, "b", 60)
    store._db.execute("UPDATE path_lease_log SET epoch=? WHERE event='reclaimed'", (bad,))
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match="epoch"):
        store.release(first.lease_id, "a")
    assert _snapshot(store) == before


@pytest.mark.parametrize("bad", [None, 0, -1, 1.5, "broken", b"1"])
def test_claim_log_checks_only_requested_epochs(store: PathLeaseStore, bad: object) -> None:
    lease = store.acquire(*KEY, "a", 60)
    store.renew(lease.lease_id, "a", 120)
    store._db.execute("UPDATE path_lease_log SET epoch=? WHERE event='minted'", (bad,))
    before = _snapshot(store)
    assert store.claim_log(*KEY, limit=1)[0]["epoch"] == 1
    with pytest.raises(LeaseConflictError, match="epoch"):
        store.claim_log(*KEY)
    assert _snapshot(store) == before


def test_absent_row_stale_read_preserves_zero_in_log(store: PathLeaseStore) -> None:
    with pytest.raises(LeaseConflictError, match="stale_read"):
        store.acquire(*KEY, "a", 60, expect_epoch=1)
    assert store.claim_log(*KEY)[0]["epoch"] == 0


@pytest.mark.parametrize("state", ["pending", "HELD", "", b"released"])
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("operation", ["check", "list", "takeover", "stale", "renew", "release"])
def test_unknown_state_cannot_hide_or_replace_a_generation(
    store: PathLeaseStore, state: object, expired: bool, operation: str
) -> None:
    lease = store.acquire(*KEY, "first", 60)
    store._db.execute("UPDATE path_leases SET state=?, expires_at=?", (state, 0 if expired else lease.expires_at))
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match="invalid stored path lease state"):
        if operation == "check":
            store.check(*KEY)
        elif operation == "list":
            store.read_all()
        elif operation == "renew":
            store.renew(lease.lease_id, "first", 120)
        elif operation == "release":
            store.release(lease.lease_id, "first")
        else:
            store.acquire(*KEY, "second", 60, expect_epoch=lease.epoch if operation == "takeover" else 0)
    assert _snapshot(store) == before
    assert [entry["event"] for entry in store.claim_log(*KEY)] == ["minted"]


@pytest.mark.parametrize("bad", [0, -1, 1.5, "broken", b"1"])
def test_new_table_rejects_invalid_epoch_at_write(store: PathLeaseStore, bad: object) -> None:
    store.acquire(*KEY, "a", 60)
    before = _snapshot(store)
    with pytest.raises(sqlite3.IntegrityError):
        store._db.execute("UPDATE path_leases SET epoch=?", (bad,))
    assert _snapshot(store) == before


@pytest.mark.parametrize("released", [True, False])
@pytest.mark.parametrize("bad", [1.5, "broken", b"1"])
@pytest.mark.parametrize("list_all", [True, False])
def test_vacancy_requires_valid_epoch(store: PathLeaseStore, released: bool, bad: object, list_all: bool) -> None:
    lease = store.acquire(*KEY, "a", 60)
    if released:
        store.release(lease.lease_id, "a")
    else:
        store._db.execute("UPDATE path_leases SET expires_at=0")
    _corrupt_epoch(store, bad)
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match="epoch"):
        store.read_all() if list_all else store.check(*KEY)
    assert _snapshot(store) == before


@pytest.mark.parametrize("bad", ["broken", float("-inf"), float("inf"), b"1"])
@pytest.mark.parametrize("list_all", [True, False])
def test_released_deadline_still_requires_validation(store: PathLeaseStore, bad: object, list_all: bool) -> None:
    lease = store.acquire(*KEY, "a", 60)
    store.release(lease.lease_id, "a")
    store._db.execute("UPDATE path_leases SET expires_at=?", (bad,))
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match="expires_at"):
        store.read_all() if list_all else store.check(*KEY)
    assert _snapshot(store) == before


class _IntSubclass(int):
    pass


@pytest.mark.parametrize(
    "bad", [0.0, -0.0, False, True, None, float("nan"), float("inf"), float("-inf"), 1.0, 2**63, _IntSubclass(1)]
)
def test_stale_read_log_needs_plain_integer(store: PathLeaseStore, bad: object) -> None:
    with pytest.raises(LeaseConflictError, match="stale_read"):
        store.acquire(*KEY, "a", 60, expect_epoch=1)
    before = _snapshot(store)
    # SQLite normally coerces False and 0.0 to integer zero before retrieval.
    store._db.row_factory = lambda _cursor, row: (*row[:4], bad, *row[5:])
    try:
        with pytest.raises(LeaseConflictError, match="epoch"):
            store.claim_log(*KEY)
    finally:
        store._db.row_factory = None
    assert _snapshot(store) == before


@pytest.mark.parametrize("operation", ["renew", "release"])
@pytest.mark.parametrize("defect", ["duplicate", "blank_repo", "empty_scope", "blob_repo", "blob_scope"])
def test_invalid_successor_cannot_attribute_rejection(store: PathLeaseStore, operation: str, defect: str) -> None:
    first = store.acquire(*KEY, "a", 60)
    store.release(first.lease_id, "a")
    second = store.acquire(*KEY, "b", 60)
    if defect == "duplicate":
        store.release(second.lease_id, "b")
        store.acquire(*KEY, "c", 60)
        store._db.execute("UPDATE path_lease_log SET abandoned_lease_id=? WHERE event='reclaimed'", (first.lease_id,))
    else:
        repo = {"blank_repo": "  ", "blob_repo": b"repo"}.get(defect, KEY[0])
        scope = {"empty_scope": "", "blob_scope": b"scope"}.get(defect, KEY[1])
        store._db.execute("UPDATE path_lease_log SET repo=?, scope=? WHERE event='reclaimed'", (repo, scope))
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match="successor"):
        if operation == "renew":
            store.renew(first.lease_id, "a", 60)
        else:
            store.release(first.lease_id, "a")
    assert _snapshot(store) == before


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE path_leases SET epoch=2",
        "UPDATE path_leases SET owner='other'",
        "UPDATE path_leases SET lease_id='other'",
        "UPDATE path_lease_log SET epoch=1.5",
        "UPDATE path_lease_log SET event='unknown'",
        "UPDATE path_lease_log SET event='reclaimed'",
        "DELETE FROM path_lease_log",
    ],
)
def test_path_generation_must_match_latest_accepted_decision(store: PathLeaseStore, damage: str) -> None:
    first = store.acquire(*KEY, "a", 60)
    if damage.startswith("DELETE"):
        store.release(first.lease_id, "a")
        assert store.acquire(*KEY, "b", 60).epoch == 2
    store._db.execute(damage)
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError, match="history|epoch"):
        store.check(*KEY)
    assert _snapshot(store) == before


@pytest.mark.parametrize("operation", ["renew", "release"])
@pytest.mark.parametrize("damage", ["restored", "successor_restored", "successor_missing"])
def test_conflicting_path_history_cannot_authorize_a_rejection(
    store: PathLeaseStore, operation: str, damage: str
) -> None:
    lease = store.acquire(*KEY, "a", 60)
    store.release(lease.lease_id, "a")
    if damage != "restored":
        successor = store.acquire(*KEY, "b", 60)
        store.release(successor.lease_id, "b")
    if damage == "successor_missing":
        store._db.execute("DELETE FROM path_leases")
    else:
        store._db.execute("UPDATE path_leases SET state='held'")
    before = _snapshot(store)
    with pytest.raises(LeaseConflictError) as conflict:
        if operation == "renew":
            store.renew(lease.lease_id, "other", 60)
        else:
            store.release(lease.lease_id, "other")
    assert _snapshot(store) == before
    assert "history" in str(conflict.value)
