"""SQLite WAL ledger for the ejection responder (#4920).

Idempotency keys are stored by ``staff.idempotency.IdempotencyStore``.
One live owner per action type is stored by ``path_lease_store.PathLeaseStore``.
Evicted heads, issue bindings, lanes, provider circuit state and audit rows
live in this ledger. Callers talk to these methods only.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from path_lease_store import LeaseConflictError, PathLeaseStore
from staff.idempotency import IdempotencyStore, Reservation

_T = TypeVar("_T")
LEASE_REPO = "ejection-responder"
PRINCIPAL = "ejection-responder"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS evicted_heads (
    repo TEXT NOT NULL,
    head_oid TEXT NOT NULL,
    PRIMARY KEY (repo, head_oid)
);
CREATE TABLE IF NOT EXISTS issue_bindings (
    repo TEXT NOT NULL,
    signature TEXT NOT NULL,
    issue_number INTEGER NOT NULL,
    PRIMARY KEY (repo, signature)
);
CREATE TABLE IF NOT EXISTS issue_seq (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_n INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS lanes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_id TEXT NOT NULL UNIQUE,
    repo TEXT NOT NULL,
    signature TEXT NOT NULL,
    host TEXT NOT NULL,
    provider TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (repo, signature)
);
CREATE TABLE IF NOT EXISTS provider_state (
    provider TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL,
    blocked_until REAL NOT NULL,
    circuit_open INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reconcile_stamp (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    pr INTEGER NOT NULL,
    head_oid TEXT NOT NULL,
    requester TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (repo, pr, head_oid)
);
"""


def _file_journal_mode(path: Path) -> str:
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute("PRAGMA journal_mode").fetchone()
    finally:
        conn.close()
    return str(row[0]).lower() if row else ""


class EjectionLedger:
    """WAL-backed responder state. One connection, explicit transactions."""

    def __init__(self, state_path: Path, idempotency_path: Path, lease_path: Path) -> None:
        self.state_path = Path(state_path)
        self.idempotency_path = Path(idempotency_path)
        self.lease_path = Path(lease_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.state_path), isolation_level=None, check_same_thread=False, timeout=30.0)
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._idem = IdempotencyStore(self.idempotency_path)
        self._leases = PathLeaseStore(self.lease_path)

    def journal_mode(self) -> str:
        row = self._db.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row else ""

    def backing_journal_modes(self) -> dict[str, str]:
        """Journal mode of each database the responder writes."""
        return {
            "state": self.journal_mode(),
            "idempotency": _file_journal_mode(self.idempotency_path),
            "lease": _file_journal_mode(self.lease_path),
        }

    def _txn(self, body: Callable[[], _T]) -> _T:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                result = body()
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            return result

    def reserve(self, key: str, payload_hash: str, *, endpoint: str) -> Reservation:
        return self._idem.reserve(key, endpoint, PRINCIPAL, payload_hash)

    def complete(self, key: str, *, endpoint: str, operation_id: str, body: str) -> None:
        self._idem.complete(key, endpoint, PRINCIPAL, 200, {}, body, operation_id=operation_id)

    def release(self, key: str, *, endpoint: str, operation_id: str) -> None:
        self._idem.release(key, endpoint, PRINCIPAL, operation_id=operation_id)

    def try_lease(self, action: str, process_id: str, ttl: float = 120.0) -> bool:
        """One owner per action type. The same process may renew its own lease."""
        try:
            self._leases.acquire(LEASE_REPO, action, process_id, ttl)
        except LeaseConflictError:
            return False
        return True

    def release_lease(self, action: str, process_id: str) -> None:
        current = self._leases.check(LEASE_REPO, action)
        if current is None or current.owner != process_id:
            return
        self._leases.release(current.lease_id, process_id)

    def remember_evicted_head(self, repo: str, head_oid: str) -> None:
        self._db.execute(
            "INSERT INTO evicted_heads (repo, head_oid) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (repo, head_oid),
        )

    def is_evicted_head(self, repo: str, head_oid: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM evicted_heads WHERE repo = ? AND head_oid = ?",
            (repo, head_oid),
        ).fetchone()
        return row is not None

    def issue_for_signature(self, repo: str, signature: str) -> int | None:
        row = self._db.execute(
            "SELECT issue_number FROM issue_bindings WHERE repo = ? AND signature = ?",
            (repo, signature),
        ).fetchone()
        return int(row[0]) if row else None

    def bind_issue(self, repo: str, signature: str, number: int) -> None:
        self._db.execute(
            "INSERT INTO issue_bindings (repo, signature, issue_number) VALUES (?, ?, ?) "
            "ON CONFLICT(repo, signature) DO UPDATE SET issue_number = excluded.issue_number",
            (repo, signature, number),
        )

    def allocate_issue_number(self) -> int:
        def _body() -> int:
            row = self._db.execute("SELECT next_n FROM issue_seq WHERE id = 1").fetchone()
            if row is None:
                self._db.execute("INSERT INTO issue_seq (id, next_n) VALUES (1, 2)")
                return 1
            number = int(row[0])
            self._db.execute("UPDATE issue_seq SET next_n = ? WHERE id = 1", (number + 1,))
            return number

        return self._txn(_body)

    def lane_for_signature(self, repo: str, signature: str) -> str | None:
        row = self._db.execute(
            "SELECT lane_id FROM lanes WHERE repo = ? AND signature = ?",
            (repo, signature),
        ).fetchone()
        return str(row[0]) if row else None

    def active_lanes(self, host: str) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM lanes WHERE host = ?", (host,)).fetchone()
        return int(row[0]) if row else 0

    def record_lane(self, lane_id: str, repo: str, signature: str, host: str, provider: str, created_at: str) -> None:
        self._db.execute(
            "INSERT INTO lanes (lane_id, repo, signature, host, provider, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (lane_id, repo, signature, host, provider, created_at),
        )

    def record_review(self, repo: str, pr: int, head_oid: str, requester: str, created_at: str) -> None:
        self._db.execute(
            "INSERT INTO review_routes (repo, pr, head_oid, requester, created_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(repo, pr, head_oid) DO NOTHING",
            (repo, pr, head_oid, requester, created_at),
        )

    def list_reviews(self) -> list[dict[str, str | int]]:
        rows = self._db.execute(
            "SELECT repo, pr, head_oid, requester, created_at FROM review_routes ORDER BY id"
        ).fetchall()
        return [
            {
                "repo": str(row[0]),
                "pr": int(row[1]),
                "head_oid": str(row[2]),
                "requester": str(row[3]),
                "created_at": str(row[4]),
            }
            for row in rows
        ]

    def list_dispatches(self) -> list[dict[str, str]]:
        rows = self._db.execute(
            "SELECT lane_id, repo, signature, host, provider, created_at FROM lanes ORDER BY id"
        ).fetchall()
        return [
            {
                "lane_id": str(row[0]),
                "repo": str(row[1]),
                "signature": str(row[2]),
                "host": str(row[3]),
                "provider": str(row[4]),
                "created_at": str(row[5]),
            }
            for row in rows
        ]

    def record_provider_failure(self, provider: str, *, now: float, delay: float, threshold: int) -> int:
        def _body() -> int:
            row = self._db.execute(
                "SELECT consecutive_failures, circuit_open FROM provider_state WHERE provider = ?",
                (provider,),
            ).fetchone()
            count = (int(row[0]) if row else 0) + 1
            opened = 1 if count >= threshold or (row is not None and int(row[1]) == 1) else 0
            self._db.execute(
                "INSERT INTO provider_state (provider, consecutive_failures, blocked_until, circuit_open) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(provider) DO UPDATE SET "
                "consecutive_failures = excluded.consecutive_failures, "
                "blocked_until = excluded.blocked_until, circuit_open = excluded.circuit_open",
                (provider, count, now + delay, opened),
            )
            return count

        return self._txn(_body)

    def record_provider_success(self, provider: str) -> None:
        self._db.execute(
            "INSERT INTO provider_state (provider, consecutive_failures, blocked_until, circuit_open) "
            "VALUES (?, 0, 0, 0) ON CONFLICT(provider) DO UPDATE SET "
            "consecutive_failures = 0, blocked_until = 0, circuit_open = 0",
            (provider,),
        )

    def failure_streak(self, provider: str) -> int:
        row = self._db.execute(
            "SELECT consecutive_failures FROM provider_state WHERE provider = ?",
            (provider,),
        ).fetchone()
        return int(row[0]) if row else 0

    def circuit_open(self, provider: str) -> bool:
        row = self._db.execute("SELECT circuit_open FROM provider_state WHERE provider = ?", (provider,)).fetchone()
        return bool(row and int(row[0]) == 1)

    def blocked_until(self, provider: str) -> float:
        row = self._db.execute("SELECT blocked_until FROM provider_state WHERE provider = ?", (provider,)).fetchone()
        return float(row[0]) if row else 0.0

    def append_audit(self, payload: str) -> None:
        self._db.execute("INSERT INTO audits (payload) VALUES (?)", (payload,))

    def audit_count(self) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM audits").fetchone()
        return int(row[0]) if row else 0

    def last_reconcile(self) -> datetime | None:
        row = self._db.execute("SELECT last_at FROM reconcile_stamp WHERE id = 1").fetchone()
        if row is None:
            return None
        return datetime.fromisoformat(str(row[0]))

    def mark_reconcile(self, at: datetime) -> None:
        stamp = at.isoformat()
        self._db.execute(
            "INSERT INTO reconcile_stamp (id, last_at) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET last_at = excluded.last_at",
            (stamp,),
        )
