"""A shared SQLite connection must not expose an unfinished path lease decision."""

from __future__ import annotations

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from path_lease_store import LeaseConflictError, PathLeaseStore


@pytest.mark.parametrize("operation", ["check", "read_all", "claim_log", "acquire"])
def test_shared_store_isolates_pending_mint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    """Pause after both writes. Abort for readers and commit for the competing writer."""
    key = ("repo", "pr:42")
    pending, resume, started = Event(), Event(), Event()
    with closing(PathLeaseStore(tmp_path / "leases.db")) as store, ThreadPoolExecutor(max_workers=2) as workers:
        log = store._log

        def pause_first_log(*args: Any, **kwargs: Any) -> None:
            log(*args, **kwargs)
            if pending.is_set():
                return
            pending.set()
            assert resume.wait(timeout=10)
            if operation != "acquire":
                raise RuntimeError("abort mint")

        def peer() -> object:
            started.set()
            if operation == "check":
                return store.check(*key)
            if operation == "read_all":
                return store.read_all()
            if operation == "claim_log":
                return store.claim_log(*key)
            return store.acquire(*key, "other", 600)

        monkeypatch.setattr(store, "_log", pause_first_log)
        first = workers.submit(store.acquire, *key, "first", 600)
        try:
            assert pending.wait(timeout=5)
            second = workers.submit(peer)
            assert started.wait(timeout=5)
            # Give the peer a chance to finish on an unprotected connection.
            # Assert its actual result below, independent of scheduling speed.
            wait([second], timeout=0.25)
        finally:
            resume.set()

        if operation == "acquire":
            winner = first.result(timeout=5)
            with pytest.raises(LeaseConflictError, match="already leased"):
                second.result(timeout=5)
            assert store.check(*key) == winner
            assert [(row["owner"], row["outcome"]) for row in store.claim_log(*key)] == [
                ("first", "accepted"),
                ("other", "rejected"),
            ]
        else:
            with pytest.raises(RuntimeError, match="abort mint"):
                first.result(timeout=5)
            assert second.result(timeout=5) == (None if operation == "check" else [])
            assert store.check(*key) is None
            assert store.claim_log(*key) == []


def test_failed_commit_does_not_leak_a_pending_lease(tmp_path: Path) -> None:
    """Even when SQLite refuses COMMIT, the next caller gets a clean connection."""
    key = ("repo", "pr:42")

    def refuse_commit(action: int, arg: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(PathLeaseStore(tmp_path / "leases.db")) as store:
        store._db.set_authorizer(refuse_commit)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            store.acquire(*key, "first", 600)
        store._db.set_authorizer(None)
        assert store.check(*key) is None
        assert store.claim_log(*key) == []
        assert store.acquire(*key, "other", 600).epoch == 1


def test_cancelled_begin_releases_path_lease_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "leases.db"
    key = ("repo", "pr:42")
    with closing(PathLeaseStore(path)) as store, closing(PathLeaseStore(path)) as peer:
        db = store._db

        class InterruptBegin:
            @property
            def in_transaction(self) -> bool:
                return db.in_transaction

            def execute(self, sql: str) -> sqlite3.Cursor:
                cursor = db.execute(sql)
                if sql == "BEGIN IMMEDIATE":
                    assert db.in_transaction
                    raise asyncio.CancelledError
                return cursor

        with monkeypatch.context() as patch:
            patch.setattr(store, "_db", InterruptBegin())
            with pytest.raises(asyncio.CancelledError):
                store.acquire(*key, "first", 600)

        assert not db.in_transaction
        assert peer.check(*key) is None
        assert peer.claim_log(*key) == []
        lease = peer.acquire(*key, "other", 600)
        assert lease.epoch == 1
        store.release(lease.lease_id, lease.owner)
        assert peer.check(*key) is None


def test_nested_begin_preserves_path_lease_callers_transaction(tmp_path: Path) -> None:
    with closing(PathLeaseStore(tmp_path / "leases.db")) as store:
        store._db.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
                store.acquire("repo", "pr:42", "first", 600)
            assert store._db.in_transaction
        finally:
            store._db.rollback()


def test_concurrent_first_mint_cannot_look_like_a_missing_row(tmp_path: Path) -> None:
    """Commit on another WAL connection after the vacancy read but before the log read."""
    path = tmp_path / "leases.db"
    key = ("repo", "src/Widget.py")
    with closing(PathLeaseStore(path)) as reader, closing(PathLeaseStore(path)) as writer:

        def mint_before_history_read(sql: str) -> None:
            if "FROM path_lease_log" in sql:
                writer.acquire(*key, "first", 600)

        reader._db.set_trace_callback(mint_before_history_read)
        try:
            assert reader.check(*key) is None
        finally:
            reader._db.set_trace_callback(None)
        assert not reader._db.in_transaction
        current = reader.check(*key)
        assert current is not None and current.owner == "first"
