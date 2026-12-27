"""Durable job-board fences and lease TTL rows (#4270 B-09).

These rows used to live in two process dicts, so a dashboard restart stranded every
holder: its fence stopped matching and its lease was never swept. They now live in the
claim-state SQLite database, next to the compare-and-set claim rows.

``JobBoardRows`` is mixed into ``coordination.claim_state.ClaimStateStore``, which owns
the connection, the lock and the busy-retry policy.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, TypeVar

_T = TypeVar("_T")

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS job_fences ("
    "  repo TEXT NOT NULL,"
    "  issue INTEGER NOT NULL,"
    "  fence INTEGER NOT NULL,"
    "  PRIMARY KEY (repo, issue)"
    ")",
    "CREATE TABLE IF NOT EXISTS job_leases ("
    "  repo_key TEXT NOT NULL,"
    "  issue INTEGER NOT NULL,"
    "  repo TEXT NOT NULL,"
    "  agent TEXT NOT NULL,"
    "  session TEXT NOT NULL,"
    "  fence INTEGER NOT NULL,"
    "  expires_at REAL NOT NULL,"
    "  ttl_hours REAL NOT NULL,"
    "  lease_token INTEGER,"
    "  release_failures INTEGER NOT NULL DEFAULT 0,"
    "  PRIMARY KEY (repo_key, issue)"
    ")",
)
_LEASE_COLUMNS = "repo, issue, agent, session, fence, expires_at, ttl_hours, release_failures, lease_token"
# A swept row is only touched while it is still the same lease: a claim or a renewal
# replaces the session, the fence or the expiry.
_SAME_LEASE = "repo_key = ? AND issue = ? AND session = ? AND fence = ? AND expires_at = ?"


@dataclass(frozen=True)
class JobLeaseRow:
    """One heartbeated job-board lease; ``expires_at`` is a UTC epoch."""

    repo: str
    issue: int
    agent: str
    session: str
    fence: int
    expires_at: float
    ttl_hours: float
    release_failures: int = 0
    lease_token: int | None = None


@dataclass(frozen=True)
class JobLeaseSnapshot:
    """A job and the held deadline or last closed issue token observed at verification."""

    job: JobLeaseRow
    issue_deadline: float | None
    closed_issue_token: int | None

    def require_live_heartbeat(self, proposed_expiry: float) -> None:
        """Both the original reservation and the proposed deadline must still be live."""
        from coordination.lease_expiry import is_expired

        now = time.time()
        deadlines = (self.job.expires_at, self.issue_deadline, proposed_expiry)
        if any(is_expired(deadline, now=now) for deadline in deadlines):
            raise StaleFenceError(f"expired heartbeat for {self.job.repo}#{self.job.issue}")


class StaleFenceError(RuntimeError):
    """Release/heartbeat fence does not match the current lease epoch."""

    def to_detail(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "held_by": "",
            "reason": "stale fence",
            "expires_at": None,
            "guidance": "Re-read GET /api/coordination/claims for the current fence.",
        }


class JobBoardRows:
    """Fence and lease-row operations; the host class supplies the connection."""

    _db: sqlite3.Connection
    _lock: threading.RLock
    _execute: Callable[..., sqlite3.Cursor]
    _retry: Callable[[Callable[[], Any]], Any]

    def _create_job_board_tables(self) -> None:
        for statement in _SCHEMA:
            self._execute(statement)

        def migrate() -> None:
            if not any(col["name"] == "lease_token" for col in self._db.execute("PRAGMA table_info(job_leases)")):
                self._db.execute("ALTER TABLE job_leases ADD COLUMN lease_token INTEGER")

        self._in_transaction(migrate)

    def _in_transaction(self, work: Callable[[], _T]) -> _T:
        """Run ``work`` in one ``BEGIN IMMEDIATE`` transaction, so other workers wait their turn."""

        def _mutate() -> _T:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                result = work()
                self._db.execute("COMMIT")
            except Exception:
                # A failed COMMIT leaves the transaction open; without the rollback every
                # later BEGIN on this connection would fail.
                self._db.execute("ROLLBACK")
                raise
            return result

        with self._lock:
            return self._retry(_mutate)

    @staticmethod
    def _job_key(repo: str, issue: int) -> tuple[str, int]:
        return repo.casefold(), int(issue)

    def _same_lease(self, row: JobLeaseRow) -> tuple[Any, ...]:
        return (*self._job_key(row.repo, row.issue), row.session, row.fence, row.expires_at)

    def mint_fence(self, repo: str, issue: int, *, lease_token: int | None = None) -> int:
        """The next fence for ``repo#issue``: one more than any fence ever minted for it."""
        key = self._job_key(repo, issue)

        def _work() -> int:
            if lease_token is not None:
                from coordination.claim_state import validate_lease_token

                current = self._db.execute(
                    "SELECT 1 FROM issue_claims WHERE repo = ? AND kind = 'issue' AND issue = ? "
                    "AND state = 'held' AND token = ?",
                    (*key, validate_lease_token(lease_token)),
                ).fetchone()
                if current is None:
                    raise StaleFenceError(f"issue lease replaced before fencing {repo}#{issue}")
            self._db.execute(
                "INSERT INTO job_fences (repo, issue, fence) VALUES (?, ?, 1) "
                "ON CONFLICT (repo, issue) DO UPDATE SET fence = fence + 1",
                key,
            )
            row = self._db.execute("SELECT fence FROM job_fences WHERE repo = ? AND issue = ?", key).fetchone()
            return int(row["fence"])

        return self._in_transaction(_work)

    def current_fence(self, repo: str, issue: int) -> int:
        """The last fence minted for ``repo#issue``, or 0 when none was."""
        with self._lock:
            row = self._execute(
                "SELECT fence FROM job_fences WHERE repo = ? AND issue = ?", self._job_key(repo, issue)
            ).fetchone()
        return int(row["fence"]) if row is not None else 0

    def unheld_issue_token(self, repo: str, issue: int) -> int | None:
        """Legacy jobs require an unheld issue. Keep its token to detect a claim released between checks."""
        with self._lock:
            claim = self._execute(
                "SELECT state, token FROM issue_claims WHERE repo = ? AND kind = 'issue' AND issue = ?",
                self._job_key(repo, issue),
            ).fetchone()
        if claim is None:
            return None
        if claim["state"] != "unheld":
            raise StaleFenceError(f"unbound job lease for {repo}#{issue}")
        return int(claim["token"])

    def _require_live_renewal(self, previous: JobLeaseSnapshot, row: JobLeaseRow) -> None:
        """Recheck the snapshot taken before the remote call after BEGIN IMMEDIATE, including on busy retries."""
        from coordination.claim_state import claim_deadline

        previous.require_live_heartbeat(row.expires_at)
        if self.get_job_lease(row.repo, row.issue) != previous.job:
            raise StaleFenceError(f"job lease changed during heartbeat for {row.repo}#{row.issue}")
        if row.lease_token is None:
            if self.unheld_issue_token(row.repo, row.issue) != previous.closed_issue_token:
                raise StaleFenceError(f"issue claimed during legacy heartbeat for {row.repo}#{row.issue}")
            return
        claim = self._db.execute(
            "SELECT expires_at, updated_at FROM issue_claims "
            "WHERE repo = ? AND kind = 'issue' AND issue = ? AND state = 'held'",
            self._job_key(row.repo, row.issue),
        ).fetchone()
        # Same-holder renewals keep their token. The UPDATE also checks the holder and token.
        deadline = claim_deadline(claim) if claim is not None else None
        if deadline != previous.issue_deadline:
            raise StaleFenceError(f"issue lease changed for {row.repo}#{row.issue}")

    def renew_job_lease(self, previous: JobLeaseSnapshot, *, expires_at: float, ttl_hours: float) -> None:
        """Only the verified epoch may receive a new deadline and a fresh retry budget."""
        renewed = replace(previous.job, expires_at=expires_at, ttl_hours=ttl_hours, release_failures=0)
        self._write_job_lease(renewed, renewal_of=previous)

    def put_job_lease(self, row: JobLeaseRow) -> None:
        """Store a newly claimed job with a full release-retry budget."""
        self._write_job_lease(row, renewal_of=None)

    def _write_job_lease(self, row: JobLeaseRow, *, renewal_of: JobLeaseSnapshot | None) -> None:
        values = (
            *self._job_key(row.repo, row.issue),
            row.repo,
            row.agent,
            row.session,
            int(row.fence),
            float(row.expires_at),
            float(row.ttl_hours),
            row.lease_token,
        )

        def persist() -> None:
            if renewal_of is not None:
                self._require_live_renewal(renewal_of, row)
            if renewal_of is not None or row.lease_token is not None:
                if self.current_fence(row.repo, row.issue) != row.fence:
                    raise StaleFenceError(f"job fence replaced for {row.repo}#{row.issue}")
            if row.lease_token is not None:
                from coordination.claim_state import validate_lease_token

                # Publish the verified job deadline and issue reservation together. A delayed
                # claim or heartbeat must never overwrite another worker's replacement.
                changed = self._db.execute(
                    "UPDATE issue_claims SET expires_at = ? WHERE repo = ? AND kind = 'issue' AND issue = ? "
                    "AND state = 'held' AND agent = ? AND session = ? AND token = ?",
                    (
                        row.expires_at,
                        *self._job_key(row.repo, row.issue),
                        row.agent,
                        row.session,
                        validate_lease_token(row.lease_token),
                    ),
                )
                if changed.rowcount != 1:
                    raise StaleFenceError(f"issue lease replaced for {row.repo}#{row.issue}")
            self._db.execute(
                "INSERT OR REPLACE INTO job_leases "
                "(repo_key, issue, repo, agent, session, fence, expires_at, ttl_hours, lease_token, release_failures) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                values,
            )
            if renewal_of is not None:
                # The writes themselves can outlast a deadline. Roll back both rows together.
                renewal_of.require_live_heartbeat(row.expires_at)

        self._in_transaction(persist)

    def get_job_lease(self, repo: str, issue: int) -> JobLeaseRow | None:
        with self._lock:
            row = self._execute(
                f"SELECT {_LEASE_COLUMNS} FROM job_leases WHERE repo_key = ? AND issue = ?",  # noqa: S608
                self._job_key(repo, issue),
            ).fetchone()
        return self._lease_from(row) if row is not None else None

    def list_job_leases(self) -> list[JobLeaseRow]:
        with self._lock:
            rows = self._execute(
                f"SELECT {_LEASE_COLUMNS} FROM job_leases ORDER BY repo_key, issue"  # noqa: S608
            ).fetchall()
        return [self._lease_from(row) for row in rows]

    def forget_job_lease(self, row: JobLeaseRow) -> bool:
        """Delete ``row`` unless a newer claim or renewal replaced it; True when it was deleted."""
        with self._lock:
            cursor = self._execute(f"DELETE FROM job_leases WHERE {_SAME_LEASE}", self._same_lease(row))  # noqa: S608
        return cursor.rowcount > 0

    def count_job_release_failure(self, row: JobLeaseRow) -> int:
        """Record one failed release of ``row``; 0 when the row was replaced and the failure is moot."""
        same = self._same_lease(row)

        def _work() -> int:
            changed = self._db.execute(
                f"UPDATE job_leases SET release_failures = release_failures + 1 WHERE {_SAME_LEASE}",  # noqa: S608
                same,
            ).rowcount
            if not changed:
                return 0
            found = self._db.execute(
                f"SELECT release_failures FROM job_leases WHERE {_SAME_LEASE}",  # noqa: S608
                same,
            ).fetchone()
            return int(found["release_failures"])

        return self._in_transaction(_work)

    def purge_job_board_rows(self) -> None:
        """Delete every fence and lease row (tests)."""
        with self._lock:
            self._execute("DELETE FROM job_fences")
            self._execute("DELETE FROM job_leases")

    @staticmethod
    def _lease_from(row: sqlite3.Row) -> JobLeaseRow:
        return JobLeaseRow(
            repo=str(row["repo"]),
            issue=int(row["issue"]),
            agent=str(row["agent"]),
            session=str(row["session"]),
            fence=int(row["fence"]),
            expires_at=float(row["expires_at"]),
            ttl_hours=float(row["ttl_hours"]),
            release_failures=int(row["release_failures"]),
            lease_token=row["lease_token"],
        )
