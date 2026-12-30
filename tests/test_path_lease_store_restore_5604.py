from __future__ import annotations

import ast
import inspect
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import path_lease_store as path_lease_store_mod
import pytest
from path_lease_store import LeaseConflictError, PathLeaseStore

MAX_SQLITE_INTEGER = (1 << 63) - 1


def _snapshot_db(src: Path, dst: Path) -> Path:
    """Back up the committed database, including WAL pages."""
    with closing(sqlite3.connect(src)) as source, closing(sqlite3.connect(dst)) as target:
        source.backup(target)
    return dst


def _restore_path_leases_from_snapshot(live_db: Path, snap_db: Path) -> None:
    """Overwrite path_leases in live_db from an older snapshot while keeping newer path_lease_log."""
    with closing(sqlite3.connect(snap_db)) as s_conn:
        snap_rows = s_conn.execute("SELECT * FROM path_leases").fetchall()
    with closing(sqlite3.connect(live_db)) as l_conn:
        l_conn.execute("DELETE FROM path_leases")
        if snap_rows:
            placeholders = ",".join("?" for _ in snap_rows[0])
            l_conn.executemany(f"INSERT INTO path_leases VALUES ({placeholders})", snap_rows)
        l_conn.commit()


def _db_state(db_path: Path) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    with closing(sqlite3.connect(db_path)) as conn:
        leases = conn.execute("SELECT * FROM path_leases ORDER BY lease_id").fetchall()
        logs = conn.execute("SELECT * FROM path_lease_log ORDER BY id").fetchall()
    return leases, logs


def test_restored_released_row_cannot_claim_vacancy_after_newer_mint(tmp_path: Path) -> None:
    db_path = tmp_path / "leases.sqlite3"
    store = PathLeaseStore(db_path)

    first = store.acquire("Org/Repo", "src/app.py", "worker-1", 60, run_id="r1")
    store.release(first.lease_id, owner="worker-1")
    released_snap = _snapshot_db(db_path, tmp_path / "after_release.sqlite3")

    # Newer accepted mint at epoch 2
    second = store.acquire("Org/Repo", "src/app.py", "worker-2", 60, run_id="r2")
    assert second.epoch == 2

    # Restore older released epoch-1 row over newer epoch-2 decision log
    _restore_path_leases_from_snapshot(db_path, released_snap)
    before = _db_state(db_path)

    with pytest.raises(LeaseConflictError):
        store.check("Org/Repo", "src/app.py")
    with pytest.raises(LeaseConflictError):
        store.check("org/repo", "src/app.py")  # repo alias must also refuse
    with pytest.raises(LeaseConflictError):
        store.acquire("Org/Repo", "src/app.py", "worker-3", 60, run_id="r3")
    with pytest.raises(LeaseConflictError):
        store.read_all()

    # Immutability: neither path_leases nor path_lease_log mutated on conflict
    assert _db_state(db_path) == before
    # Exact path case preserved: distinct casing remains vacant
    assert store.check("Org/Repo", "src/App.py") is None


def test_restored_held_row_cannot_overrule_newer_release(tmp_path: Path) -> None:
    db_path = tmp_path / "leases.sqlite3"
    store = PathLeaseStore(db_path)

    held = store.acquire("Org/Repo", "src/mod.py", "worker-1", 60, run_id="r1")
    held_snap = _snapshot_db(db_path, tmp_path / "while_held.sqlite3")

    store.release(held.lease_id, owner="worker-1")
    # Restore held row from before the release while log keeps accepted release
    _restore_path_leases_from_snapshot(db_path, held_snap)
    before = _db_state(db_path)

    with pytest.raises(LeaseConflictError):
        store.check("Org/Repo", "src/mod.py")
    with pytest.raises(LeaseConflictError):
        store.renew(held.lease_id, owner="worker-1", ttl_seconds=60)
    with pytest.raises(LeaseConflictError):
        store.release(held.lease_id, owner="worker-1")
    with pytest.raises(LeaseConflictError):
        store.acquire("Org/Repo", "src/mod.py", "worker-2", 60, run_id="r2")

    assert _db_state(db_path) == before


def test_healthy_lease_claim_renew_release_and_rejected_attempts_succeed(tmp_path: Path) -> None:
    db_path = tmp_path / "leases.sqlite3"
    store = PathLeaseStore(db_path)

    rec = store.acquire("Org/Repo", "src/ok.py", "worker-1", 60, run_id="r1")
    # Rejected stale attempt must not break latest-accepted consistency
    with pytest.raises(LeaseConflictError):
        store.acquire("Org/Repo", "src/ok.py", "worker-2", 60, run_id="r2", expect_epoch=99)

    assert store.check("org/repo", "src/ok.py") is not None
    renewed = store.renew(rec.lease_id, owner="worker-1", ttl_seconds=120)
    assert renewed.epoch == rec.epoch
    store.release(rec.lease_id, owner="worker-1")
    assert store.check("Org/Repo", "src/ok.py") is None


def test_legacy_epoch_one_max_epoch_and_colliding_legacy_release_preserved(tmp_path: Path) -> None:
    db_path = tmp_path / "leases.sqlite3"
    store = PathLeaseStore(db_path)

    # 1. Legacy epoch-1 row with zero accepted log history remains valid
    rec = store.acquire("Org/Repo", "src/legacy.py", "worker-1", 60, run_id="r1")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM path_lease_log WHERE scope = 'src/legacy.py'")
        conn.commit()
    assert store.check("Org/Repo", "src/legacy.py") is not None
    store.release(rec.lease_id, owner="worker-1")

    # 2. Maximum epoch row remains readable/releasable when consistent with log
    max_rec = store.acquire("Org/Repo", "src/max.py", "worker-1", 60, run_id="r1")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("UPDATE path_leases SET epoch = ? WHERE lease_id = ?", (MAX_SQLITE_INTEGER, max_rec.lease_id))
        conn.execute("UPDATE path_lease_log SET epoch = ? WHERE lease_id = ?", (MAX_SQLITE_INTEGER, max_rec.lease_id))
        conn.commit()
    current = store.check("Org/Repo", "src/max.py")
    assert current and current.epoch == MAX_SQLITE_INTEGER
    store.release(max_rec.lease_id, owner="worker-1")

    # 3. Colliding legacy repo spellings block acquire/check but allow holder release(lease_id)
    c1 = store.acquire("Org/Collide", "src/dup.py", "worker-1", 60, run_id="r1")
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute("SELECT * FROM path_leases WHERE lease_id = ?", (c1.lease_id,)).fetchone()
        dup = ("legacy-dup-id", "org/collide", *row[2:])
        conn.execute(f"INSERT INTO path_leases VALUES ({','.join('?' for _ in dup)})", dup)
        conn.commit()
    with pytest.raises(LeaseConflictError):
        store.check("Org/Collide", "src/dup.py")
    store.release(c1.lease_id, owner="worker-1")


@pytest.mark.parametrize("bad_ttl", [True, False, 0, -5, float("nan"), float("inf"), float("-inf"), 10**400])
def test_invalid_ttl_and_bool_expect_epoch_rejected(tmp_path: Path, bad_ttl: Any) -> None:
    store = PathLeaseStore(tmp_path / "leases.sqlite3")
    with pytest.raises(ValueError):
        store.acquire("Org/Repo", "src/a.py", "worker-1", bad_ttl)
    with pytest.raises(ValueError):
        store.acquire("Org/Repo", "src/a.py", "worker-1", 60, expect_epoch=True)


@pytest.mark.parametrize("bad_scope", ["", "   ", "../etc/passwd", "/abs/path.py", "src/a\x00b.py"])
def test_invalid_path_keys_rejected(tmp_path: Path, bad_scope: str) -> None:
    store = PathLeaseStore(tmp_path / "leases.sqlite3")
    with pytest.raises(ValueError):
        store.acquire("Org/Repo", bad_scope, "worker-1", 60)


def test_backend_module_has_zero_bare_asserts_and_zero_prints() -> None:
    src = Path(inspect.getsourcefile(path_lease_store_mod) or "").read_text(encoding="utf-8")
    tree = ast.parse(src)
    assert [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assert)] == []
    assert [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "print"
    ] == []


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE path_lease_log SET owner='other'",
        "UPDATE path_lease_log SET lease_id='other'",
        "UPDATE path_lease_log SET outcome='ACCEPTED'",
        "UPDATE path_lease_log SET epoch=1.5",
        "UPDATE path_lease_log SET event='unknown'",
        "UPDATE path_leases SET epoch=2",
        "DELETE FROM path_leases",
        "UPDATE path_leases SET epoch=2; DELETE FROM path_lease_log",
    ],
)
def test_corrupt_evidence_never_authorizes_write(tmp_path: Path, change: str) -> None:
    path = tmp_path / "leases.db"
    with closing(PathLeaseStore(path)) as store:
        store.acquire("Org/Repo", "src", "one", 60)
        store._db.executescript(change)
        before = _db_state(path)
        with pytest.raises(LeaseConflictError):
            store.acquire("org/repo", "src", "one", 60)
        with pytest.raises(LeaseConflictError):
            store.read_all()
        assert not store._db.in_transaction
        assert _db_state(path) == before


@pytest.mark.parametrize("enumerate_all", [True, False])
def test_writer_between_row_and_history_reads_cannot_tear_snapshot(tmp_path: Path, enumerate_all: bool) -> None:
    path = tmp_path / "leases.db"
    with closing(PathLeaseStore(path)) as reader, closing(PathLeaseStore(path)) as writer:
        lease = writer.acquire("Repo", "src", "one", 60)
        released = False

        def release_before_history(sql: str) -> None:
            nonlocal released
            if "FROM path_lease_log" in sql and "ORDER BY id DESC" in sql:
                writer.release(lease.lease_id, "one")
                released = True

        reader._db.set_trace_callback(release_before_history)
        try:
            if enumerate_all:
                assert reader.read_all() == [lease]
            else:
                assert reader.check("Repo", "src") == lease
        finally:
            reader._db.set_trace_callback(None)
        assert released
        assert reader.check("Repo", "src") is None
