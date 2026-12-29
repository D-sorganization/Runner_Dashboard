from __future__ import annotations

import ast
import inspect
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

import backend.coordination.claim_state as claim_state_mod
from backend.coordination.claim_state import (
    ClaimInputValidationError,
    ClaimStateIntegrityError,
    ClaimStateStore,
    InvalidLeaseTokenError,
)


def _log_table_name(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name != 'issue_claims'"
        " AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    log_tables = [r[0] for r in rows if "log" in r[0] or "decision" in r[0] or "audit" in r[0]]
    assert log_tables, f"Expected operator claim decision/audit log table, found {[r[0] for r in rows]}"
    return log_tables[0]


def _snapshot_log(db_path: Path) -> list[tuple[Any, ...]]:
    with sqlite3.connect(db_path) as conn:
        tbl = _log_table_name(conn)
        return conn.execute(f"SELECT * FROM {tbl} ORDER BY rowid").fetchall()


def _delete_claim_row(db_path: Path, repo: str, target_id: int, kind: str = "issue") -> None:
    with sqlite3.connect(db_path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(issue_claims)").fetchall()}
        id_col = "target_id" if "target_id" in cols else "issue"
        if "target_kind" in cols:
            conn.execute(
                f"DELETE FROM issue_claims WHERE repo = ? AND target_kind = ? AND {id_col} = ?",
                (repo, kind, target_id),
            )
        else:
            conn.execute(f"DELETE FROM issue_claims WHERE repo = ? AND {id_col} = ?", (repo, target_id))
        conn.commit()


def test_missing_row_after_held_epoch_fails_closed_and_keeps_log_immutable(tmp_path: Path) -> None:
    db_path = tmp_path / "claims.db"
    store = ClaimStateStore(db_path)
    res = store.try_acquire("org/repo", 101, agent="codex", session="s1", reserve_ttl_s=60.0)
    assert res.acquired is True and res.token == 1

    _delete_claim_row(db_path, "org/repo", 101, kind="issue")
    before_log = _snapshot_log(db_path)

    with pytest.raises(ClaimStateIntegrityError):
        store.try_acquire("org/repo", 101, agent="claude", session="s2", reserve_ttl_s=60.0)

    assert _snapshot_log(db_path) == before_log


def test_missing_row_after_released_epoch_fails_closed_and_keeps_log_immutable(tmp_path: Path) -> None:
    db_path = tmp_path / "claims.db"
    store = ClaimStateStore(db_path)
    res = store.try_acquire("org/repo", 102, agent="codex", session="s1", reserve_ttl_s=60.0)
    assert res.acquired is True and res.token == 1
    store.release("org/repo", 102, agent="codex", session="s1", token=res.token)

    _delete_claim_row(db_path, "org/repo", 102, kind="issue")
    before_log = _snapshot_log(db_path)

    with pytest.raises(ClaimStateIntegrityError):
        store.try_acquire("org/repo", 102, agent="claude", session="s2", reserve_ttl_s=60.0)

    assert _snapshot_log(db_path) == before_log


def test_missing_row_after_migrated_epoch_fails_closed_and_keeps_log_immutable(tmp_path: Path) -> None:
    db_path = tmp_path / "claims.db"
    store = ClaimStateStore(db_path)
    res = store.try_acquire("org/repo", 103, agent="codex", session="s1", reserve_ttl_s=60.0)
    assert res.acquired is True

    # Simulate a durable migrated epoch in the decision log with missing issue_claims row.
    with sqlite3.connect(db_path) as conn:
        tbl = _log_table_name(conn)
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
        event_col = "event" if "event" in cols else "action"
        conn.execute(f"UPDATE {tbl} SET {event_col} = 'migrated' WHERE rowid = (SELECT MAX(rowid) FROM {tbl})")
        conn.commit()
    _delete_claim_row(db_path, "org/repo", 103, kind="issue")
    before_log = _snapshot_log(db_path)

    with pytest.raises(ClaimStateIntegrityError):
        store.try_acquire("org/repo", 103, agent="claude", session="s2", reserve_ttl_s=60.0)

    assert _snapshot_log(db_path) == before_log


def test_read_release_renew_on_missing_row_fail_closed_without_log_mutation(tmp_path: Path) -> None:
    db_path = tmp_path / "claims.db"
    store = ClaimStateStore(db_path)
    res = store.try_acquire("org/repo", 104, agent="codex", session="s1", reserve_ttl_s=60.0)
    assert res.acquired is True
    _delete_claim_row(db_path, "org/repo", 104, kind="issue")
    before_log = _snapshot_log(db_path)

    with pytest.raises(ClaimStateIntegrityError):
        store.read("org/repo", 104)
    with pytest.raises(ClaimStateIntegrityError):
        store.release("org/repo", 104, agent="codex", session="s1", token=res.token)
    if hasattr(store, "renew"):
        with pytest.raises(ClaimStateIntegrityError):
            store.renew("org/repo", 104, agent="codex", session="s1", token=res.token, reserve_ttl_s=60.0)

    assert _snapshot_log(db_path) == before_log


def test_rejected_only_history_still_mints_token_one(tmp_path: Path) -> None:
    store = ClaimStateStore(tmp_path / "claims.db")
    # Trigger a rejected attempt on a never-claimed key (e.g., mismatched expected_token).
    rej = store.try_acquire("org/repo", 105, agent="codex", session="s1", reserve_ttl_s=60.0, expected_token=99)
    assert rej.acquired is False

    first = store.try_acquire("org/repo", 105, agent="codex", session="s1", reserve_ttl_s=60.0)
    assert first.acquired is True and first.token == 1


def test_issue_and_pr_keys_remain_strictly_independent(tmp_path: Path) -> None:
    db_path = tmp_path / "claims.db"
    store = ClaimStateStore(db_path)
    issue_res = store.try_acquire("org/repo", 200, kind="issue", agent="codex", session="s1", reserve_ttl_s=60.0)
    assert issue_res.acquired is True and issue_res.token == 1
    _delete_claim_row(db_path, "org/repo", 200, kind="issue")

    with pytest.raises(ClaimStateIntegrityError):
        store.try_acquire("org/repo", 200, kind="issue", agent="claude", session="s2", reserve_ttl_s=60.0)

    pr_res = store.try_acquire("org/repo", 200, kind="pr", agent="claude", session="s2", reserve_ttl_s=60.0)
    assert pr_res.acquired is True and pr_res.token == 1


def test_concurrent_first_acquire_mints_single_token_one(tmp_path: Path) -> None:
    store = ClaimStateStore(tmp_path / "claims.db")
    barrier = threading.Barrier(2)
    results: list[Any] = []
    errors: list[BaseException] = []

    def worker(agent: str, session: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            results.append(store.try_acquire("org/repo", 300, agent=agent, session=session, reserve_ttl_s=60.0))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"a{i}", f"s{i}")) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
    winners = [r for r in results if r.acquired]
    losers = [r for r in results if not r.acquired]
    assert len(winners) == 1 and winners[0].token == 1
    assert len(losers) == 1


@pytest.mark.parametrize("bad_token", [True, False, 0, -1, 1 << 63, 10**400, float("nan"), float("inf")])
def test_rejects_bool_zero_negative_overflow_and_non_finite_tokens(tmp_path: Path, bad_token: Any) -> None:
    store = ClaimStateStore(tmp_path / "claims.db")
    with pytest.raises((ClaimInputValidationError, InvalidLeaseTokenError, ValueError)):
        store.try_acquire("org/repo", 400, agent="codex", session="s1", expected_token=bad_token)


@pytest.mark.parametrize("bad_repo", ["", "   ", "org/repo\x00", "org/repo\n", None])
def test_rejects_empty_whitespace_null_and_control_char_keys(tmp_path: Path, bad_repo: Any) -> None:
    store = ClaimStateStore(tmp_path / "claims.db")
    with pytest.raises((ClaimInputValidationError, ValueError, TypeError)):
        store.try_acquire(bad_repo, 401, agent="codex", session="s1", reserve_ttl_s=60.0)


def test_cyclic_and_deep_payload_rejected_without_recursion_error() -> None:
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ClaimInputValidationError):
        claim_state_mod._guard_acyclic_payload(cyclic)

    deep: dict[str, Any] = {}
    cur = deep
    for _ in range(32):
        nxt: dict[str, Any] = {}
        cur["k"] = nxt
        cur = nxt
    with pytest.raises(ClaimInputValidationError):
        claim_state_mod._guard_acyclic_payload(deep)


def test_backend_claim_state_has_zero_bare_asserts_and_zero_prints() -> None:
    src = Path(inspect.getsourcefile(claim_state_mod) or "").read_text(encoding="utf-8")
    tree = ast.parse(src)
    assert [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assert)] == []
    prints = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "print"
    ]
    assert prints == []
