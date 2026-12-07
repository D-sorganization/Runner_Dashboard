"""SQLite WAL lease, idempotency, and audit store for auto-arm (#4919).

One lease row per action type. One idempotency key per event. Same-head
refusals persist so a later delivery cannot requeue that head.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from auto_arm_contract import AutoArmContractError

log = logging.getLogger("dashboard.auto_arm.store")

_BUSY_RETRIES = 8
_BUSY_SLEEP_S = 0.05
_T = TypeVar("_T")


class AutoArmStore:
    """WAL-backed exclusion and dedupe for the auto-arm worker.

    Pre: ``path`` is a filesystem path the process may create.
    Post: ``journal_mode`` is WAL. ``acquire_lease`` grants a given action type
    to at most one live holder.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=30.0)
        self._execute("PRAGMA busy_timeout=30000")
        self._execute("PRAGMA journal_mode=WAL")
        self._execute(
            "CREATE TABLE IF NOT EXISTS events ("
            " idempotency_key TEXT PRIMARY KEY,"
            " repo TEXT NOT NULL,"
            " pr INTEGER NOT NULL,"
            " head_sha TEXT NOT NULL,"
            " action TEXT NOT NULL,"
            " status TEXT NOT NULL,"
            " detail TEXT NOT NULL DEFAULT '',"
            " created_at REAL NOT NULL)"
        )
        self._execute(
            "CREATE TABLE IF NOT EXISTS leases ("
            " action_type TEXT PRIMARY KEY,"
            " holder TEXT NOT NULL,"
            " acquired_at REAL NOT NULL,"
            " expires_at REAL NOT NULL)"
        )
        self._execute(
            "CREATE TABLE IF NOT EXISTS refused_heads ("
            " repo TEXT NOT NULL,"
            " pr INTEGER NOT NULL,"
            " head_sha TEXT NOT NULL,"
            " reason TEXT NOT NULL,"
            " PRIMARY KEY (repo, pr, head_sha))"
        )
        self._execute(
            "CREATE TABLE IF NOT EXISTS acted ("
            " action TEXT NOT NULL,"
            " repo TEXT NOT NULL,"
            " pr INTEGER NOT NULL,"
            " head_sha TEXT NOT NULL,"
            " PRIMARY KEY (action, repo, pr, head_sha))"
        )
        self._execute(
            "CREATE TABLE IF NOT EXISTS audit ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " event_id TEXT NOT NULL,"
            " repo TEXT NOT NULL,"
            " pr INTEGER NOT NULL,"
            " head_sha TEXT NOT NULL,"
            " action TEXT NOT NULL,"
            " outcome TEXT NOT NULL,"
            " detail TEXT NOT NULL,"
            " created_at REAL NOT NULL)"
        )

    def _retry(self, operation: Callable[[], _T]) -> _T:
        for attempt in range(_BUSY_RETRIES):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == _BUSY_RETRIES - 1:
                    raise
                time.sleep(_BUSY_SLEEP_S * (2**attempt))
        raise AutoArmContractError("sqlite retry exhausted")

    def _execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self._retry(lambda: self._db.execute(sql, parameters))

    def acquire_lease(self, action_type: str, holder: str, *, now: float, ttl_s: float = 120.0) -> bool:
        """Take or renew the single lease for ``action_type``.

        Pre: ``action_type`` and ``holder`` are non-empty and ``ttl_s`` is positive.
        Post: True only when ``holder`` owns the lease until ``now + ttl_s``.
        A different holder with an unexpired lease gets False and changes nothing.
        """
        if not action_type.strip() or not holder.strip() or ttl_s <= 0:
            raise AutoArmContractError("lease requires an action type, holder, and positive ttl")
        expires = now + ttl_s

        def _mutate() -> bool:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT holder, expires_at FROM leases WHERE action_type = ?",
                    (action_type,),
                ).fetchone()
                if row is not None and float(row[1]) > now and str(row[0]) != holder:
                    self._db.execute("ROLLBACK")
                    return False
                self._db.execute(
                    "INSERT INTO leases (action_type, holder, acquired_at, expires_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(action_type) DO UPDATE SET "
                    "holder = excluded.holder, acquired_at = excluded.acquired_at, expires_at = excluded.expires_at",
                    (action_type, holder, now, expires),
                )
                self._db.execute("COMMIT")
                return True
            except Exception:
                self._db.execute("ROLLBACK")
                raise

        return self._retry(_mutate)

    def release_lease(self, action_type: str, holder: str) -> None:
        """Drop the lease only when ``holder`` still owns it."""
        self._execute("DELETE FROM leases WHERE action_type = ? AND holder = ?", (action_type, holder))

    def lookup_event(self, key: str) -> str | None:
        """Return the stored status for an idempotency key, or None."""
        row = self._execute("SELECT status FROM events WHERE idempotency_key = ?", (key,)).fetchone()
        return str(row[0]) if row is not None else None

    def claim_event(self, key: str, *, repo: str, pr: int, head_sha: str, action: str) -> bool:
        """Insert a claimed idempotency row. Post: True only on the first claim."""
        now = time.time()
        cur = self._execute(
            "INSERT OR IGNORE INTO events (idempotency_key, repo, pr, head_sha, action, status, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'claimed', '', ?)",
            (key, repo, pr, head_sha, action, now),
        )
        return cur.rowcount == 1

    def release_event(self, key: str) -> None:
        """Drop a still-claimed key so a blocked caller can retry. Finished rows stay."""
        self._execute("DELETE FROM events WHERE idempotency_key = ? AND status = 'claimed'", (key,))

    def finish_event(self, key: str, status: str, detail: str) -> None:
        """Post: the key is no longer ``claimed``."""
        self._execute("UPDATE events SET status = ?, detail = ? WHERE idempotency_key = ?", (status, detail, key))

    def remember_refusal(self, repo: str, pr: int, head_sha: str, reason: str) -> None:
        """Persist a same-head refusal. Post: :meth:`refusal_keys` contains the key."""
        self._execute(
            "INSERT INTO refused_heads (repo, pr, head_sha, reason) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(repo, pr, head_sha) DO UPDATE SET reason = excluded.reason",
            (repo.casefold(), pr, head_sha.casefold(), reason),
        )

    def refusal_keys(self) -> set[tuple[str, int, str]]:
        rows = self._execute("SELECT repo, pr, head_sha FROM refused_heads").fetchall()
        return {(str(repo), int(pr), str(sha)) for repo, pr, sha in rows}

    def remember_success(self, action: str, repo: str, pr: int, head_sha: str) -> None:
        """Record that this action already ran for the unchanged head."""
        self._execute(
            "INSERT OR IGNORE INTO acted (action, repo, pr, head_sha) VALUES (?, ?, ?, ?)",
            (action, repo.casefold(), pr, head_sha.casefold()),
        )

    def already_acted(self, action: str, repo: str, pr: int, head_sha: str) -> bool:
        row = self._execute(
            "SELECT 1 FROM acted WHERE action = ? AND repo = ? AND pr = ? AND head_sha = ?",
            (action, repo.casefold(), pr, head_sha.casefold()),
        ).fetchone()
        return row is not None

    def record_audit(
        self, *, event_id: str, repo: str, pr: int, head_sha: str, action: str, outcome: str, detail: str
    ) -> None:
        """Append one structured audit row. Post: :meth:`audits` grew by one."""
        self._execute(
            "INSERT INTO audit (event_id, repo, pr, head_sha, action, outcome, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (event_id, repo, pr, head_sha, action, outcome, detail, time.time()),
        )

    def audits(self) -> list[dict[str, Any]]:
        rows = self._execute(
            "SELECT event_id, repo, pr, head_sha, action, outcome, detail FROM audit ORDER BY id ASC"
        ).fetchall()
        return [
            {
                "event_id": str(event_id),
                "repo": str(repo),
                "pr": int(pr),
                "head_sha": str(head_sha),
                "action": str(action),
                "outcome": str(outcome),
                "detail": str(detail),
            }
            for event_id, repo, pr, head_sha, action, outcome, detail in rows
        ]

    def close(self) -> None:
        self._db.close()
