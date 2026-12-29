"""Interrupted claim transactions must release their own locks and preserve the original failure."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from coordination.claim_state import ClaimStateStore


class _Interrupted(BaseException):
    """Simulate task cancellation without interrupting the test runner."""


class _InterruptTransaction:
    def __init__(self, db: sqlite3.Connection, failure: str) -> None:
        self._db = db
        self._failure = failure

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        if sql in {"BEGIN", "BEGIN IMMEDIATE"} and self._failure == "after_begin":
            # A pending cancellation can surface as SQLite returns from BEGIN.
            self._db.execute(sql, *args)
            raise _Interrupted
        if sql == "COMMIT" and self._failure == "before_commit":
            raise _Interrupted
        return self._db.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


def _write(store: ClaimStateStore, operation: str) -> None:
    if operation == "acquire":
        assert store.try_acquire("Tools", 1, agent="a", session="s").acquired
    elif operation == "release":
        assert store.release("Tools", 1, agent="a", session="s", token=1)
    elif operation == "force_release":
        assert store.force_release("Tools", 1, actor="hub") == 1
    else:
        assert store.mint_fence("Tools", 1) == 1


@pytest.mark.parametrize("operation", ["acquire", "release", "force_release", "fence"])
@pytest.mark.parametrize("failure", ["after_begin", "before_commit", "sqlite_rollback"])
def test_failed_write_leaves_no_partial_state_or_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, failure: str
) -> None:
    path = tmp_path / "claims.db"
    with closing(ClaimStateStore(path)) as store, closing(ClaimStateStore(path)) as peer:
        if operation in {"release", "force_release"}:
            _write(store, "acquire")
        before = store.read("Tools", 1)
        history = store.claim_log("Tools", 1)
        if failure != "sqlite_rollback":
            with monkeypatch.context() as patch:
                patch.setattr(store, "_db", _InterruptTransaction(store._db, failure))
                with pytest.raises(_Interrupted):
                    _write(store, operation)
        else:
            table = "job_fences" if operation == "fence" else "claim_decisions"
            store._db.execute(
                f"CREATE TEMP TRIGGER fail_write AFTER INSERT ON {table} "
                "BEGIN SELECT RAISE(ROLLBACK, 'write rejected'); END"
            )
            with pytest.raises(sqlite3.IntegrityError, match="write rejected"):
                _write(store, operation)
            store._db.execute("DROP TRIGGER fail_write")

        assert not store._db.in_transaction
        assert peer.read("Tools", 1) == store.read("Tools", 1) == before
        assert peer.claim_log("Tools", 1) == store.claim_log("Tools", 1) == history
        assert peer.current_fence("Tools", 1) == store.current_fence("Tools", 1) == 0
        assert peer.mint_fence("Tools", 2) == 1
        _write(store, operation)
        assert peer.verify_claim_lineage("Tools", 1).consistent


def test_interrupted_audit_begin_leaves_the_claim_store_reusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(ClaimStateStore(tmp_path / "claims.db")) as store:
        with monkeypatch.context() as patch:
            patch.setattr(store, "_db", _InterruptTransaction(store._db, "after_begin"))
            with pytest.raises(_Interrupted):
                store.verify_claim_lineage("Tools", 1)

        assert not store._db.in_transaction
        assert store.claim_log("Tools", 1) == []
        _write(store, "acquire")
        assert store.verify_claim_lineage("Tools", 1).consistent


@pytest.mark.parametrize("operation", ["fence", "audit"])
def test_failed_nested_begin_preserves_the_callers_transaction(tmp_path: Path, operation: str) -> None:
    with closing(ClaimStateStore(tmp_path / "claims.db")) as store:
        store._db.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
                if operation == "audit":
                    store.verify_claim_lineage("Tools", 1)
                else:
                    store.mint_fence("Tools", 1)
            assert store._db.in_transaction
        finally:
            store._db.rollback()
