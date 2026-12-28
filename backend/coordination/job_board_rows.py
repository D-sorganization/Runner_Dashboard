"""Durable job-board fences and lease TTL rows (#4270 B-09).

These rows used to live in two process dicts, so a dashboard restart stranded every
holder: its fence stopped matching and its lease was never swept. They now live in the
claim-state SQLite database, next to the compare-and-set claim rows.

``JobBoardRows`` is mixed into ``coordination.claim_state.ClaimStateStore``, which owns
the connection, the lock and the busy-retry policy.
"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from coordination.issue_bounds import require_sqlite_int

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
        # int() would coerce True/"1"/1.5 into issue 1 and OverflowError on
        # values past SQLite's signed 64-bit range (#5485).
        return repo.casefold(), require_sqlite_int(issue, "issue")

    def _same_lease(self, row: JobLeaseRow) -> tuple[Any, ...]:
        return (*self._job_key(row.repo, row.issue), row.session, row.fence, row.expires_at)

    @staticmethod
    def _validated_now(clock: Callable[[], float] | None) -> float:
        if clock is None:
            return time.time()
        if not callable(clock):
            raise TypeError("clock must be callable")
        now = clock()
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
            raise ValueError("clock must return a finite number")
        return float(now)

    @staticmethod
    def _reservation_deadline(row: sqlite3.Row) -> float:
        if row["expires_at"] is not None:
            return float(row["expires_at"])
        from coordination.claim_state import cas_reserve_ttl_seconds

        return float(row["updated_at"]) + cas_reserve_ttl_seconds()

    def mint_fence(
        self, repo: str, issue: int, *, lease_token: int | None = None, clock: Callable[[], float] | None = None
    ) -> int:
        """The next fence for ``repo#issue``: one more than any fence ever minted for it.

        A token-bound mint also requires the issue reservation to still be live
        when the write lock is held (#5502): the deadline instant itself is dead,
        and an expired reservation mints no fence.
        """
        key = self._job_key(repo, issue)

        def _work() -> int:
            if lease_token is not None:
                from coordination.claim_state import validate_lease_token

                current = self._db.execute(
                    "SELECT expires_at, updated_at FROM issue_claims WHERE repo = ? AND kind = 'issue' AND issue = ? "
                    "AND state = 'held' AND token = ?",
                    (*key, validate_lease_token(lease_token)),
                ).fetchone()
                if current is None:
                    raise StaleFenceError(f"issue lease replaced before fencing {repo}#{issue}")
                if self._validated_now(clock) >= self._reservation_deadline(current):
                    raise StaleFenceError(f"issue lease for {repo}#{issue} expired before fencing")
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

    def put_job_lease(self, row: JobLeaseRow, *, clock: Callable[[], float] | None = None) -> None:
        """Store ``row`` as the lease of its job, with a full release-retry budget.

        For a token-bound row the publication transaction rechecks, once the
        write lock is held, both the issue reservation and the proposed job
        deadline (#5502): either deadline at or past ``clock()`` refuses the
        publication, leaving no job row and not extending the issue epoch.
        Legacy rows (``lease_token is None``) keep their tracking-only publish.
        """
        self._validate_lease_row(row, name="row")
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
            if row.lease_token is not None:
                from coordination.claim_state import validate_lease_token

                # ``clock=None`` is the direct-store legacy call shape (existing
                # durable-row callers/tests publish snapshots without a deadline
                # judgement); the claim publication path always supplies one.
                if clock is not None:
                    now = self._validated_now(clock)
                    if float(row.expires_at) <= now:
                        raise StaleFenceError(f"job deadline for {row.repo}#{row.issue} is already expired")
                    reservation = self._db.execute(
                        "SELECT expires_at, updated_at FROM issue_claims "
                        "WHERE repo = ? AND kind = 'issue' AND issue = ? "
                        "AND state = 'held' AND agent = ? AND session = ? AND token = ?",
                        (
                            *self._job_key(row.repo, row.issue),
                            row.agent,
                            row.session,
                            validate_lease_token(row.lease_token),
                        ),
                    ).fetchone()
                    if reservation is not None and now >= self._reservation_deadline(reservation):
                        raise StaleFenceError(
                            f"issue lease for {row.repo}#{row.issue} expired before the job was recorded"
                        )
                # Publish the verified job deadline and issue reservation together. A delayed
                # claim or heartbeat must never overwrite another worker's replacement.
                if self.current_fence(row.repo, row.issue) != row.fence:
                    raise StaleFenceError(f"job fence replaced for {row.repo}#{row.issue}")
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

        self._in_transaction(persist)

    @staticmethod
    def _validate_lease_row(row: JobLeaseRow, *, name: str) -> None:
        if not isinstance(row, JobLeaseRow):
            raise TypeError(f"{name} must be a JobLeaseRow")
        if not isinstance(row.repo, str) or not row.repo.strip():
            raise ValueError(f"{name}.repo must be a non-empty string")
        if isinstance(row.issue, bool) or not isinstance(row.issue, int) or row.issue <= 0:
            raise ValueError(f"{name}.issue must be a positive int")
        for field in ("agent", "session"):
            value = getattr(row, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name}.{field} must be a non-empty string")
        if isinstance(row.fence, bool) or not isinstance(row.fence, int) or row.fence < 1:
            raise ValueError(f"{name}.fence must be a positive int")
        for field in ("expires_at", "ttl_hours"):
            value = getattr(row, field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"{name}.{field} must be a finite number")
        if row.lease_token is not None:
            from coordination.claim_state import validate_lease_token

            validate_lease_token(row.lease_token)

    def renew_job_lease(self, expected: JobLeaseRow, replacement: JobLeaseRow, *, clock: Callable[[], float]) -> None:
        """Replace ``expected`` with ``replacement`` only if the stored row is still ``expected``.

        The comparison runs inside the ``BEGIN IMMEDIATE`` write transaction, so a row
        that expired, vanished, or was renewed/replaced while a remote heartbeat call
        was in flight is fenced here (#5486) instead of being blindly overwritten.
        Legacy rows (``lease_token is None``) are fenced by the same snapshot match.
        ``clock`` returns the current UTC epoch and is read once the write lock is held:
        a lock wait or busy retry can outlive either deadline.
        """
        self._validate_lease_row(expected, name="expected")
        self._validate_lease_row(replacement, name="replacement")
        if not callable(clock):
            raise TypeError("clock must be callable")
        key = self._job_key(expected.repo, expected.issue)
        if (
            key != self._job_key(replacement.repo, replacement.issue)
            or expected.agent != replacement.agent
            or expected.session != replacement.session
            or expected.fence != replacement.fence
            or expected.lease_token != replacement.lease_token
        ):
            raise ValueError("replacement must keep the expected lease identity")

        def persist() -> None:
            now = clock()
            if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
                raise ValueError("clock must return a finite number")
            if float(now) >= float(expected.expires_at):
                raise StaleFenceError(
                    f"lease for {expected.repo}#{expected.issue} expired before the renewal was recorded"
                )
            if float(now) >= float(replacement.expires_at):
                raise StaleFenceError(f"renewal deadline for {replacement.repo}#{replacement.issue} is already expired")
            if self.current_fence(replacement.repo, replacement.issue) != replacement.fence:
                raise StaleFenceError(f"job fence replaced for {replacement.repo}#{replacement.issue}")
            # A concurrent renewal can keep the deadline. Match the entire snapshot
            # in one write, including the retry count. IS also matches legacy NULL tokens.
            changed = self._db.execute(
                "UPDATE job_leases SET expires_at = ?, ttl_hours = ?, release_failures = 0 "
                "WHERE repo_key = ? AND issue = ? AND agent = ? AND session = ? AND fence = ? "
                "AND expires_at = ? AND ttl_hours = ? AND release_failures = ? AND lease_token IS ?",
                (
                    float(replacement.expires_at),
                    float(replacement.ttl_hours),
                    *key,
                    expected.agent,
                    expected.session,
                    expected.fence,
                    float(expected.expires_at),
                    float(expected.ttl_hours),
                    expected.release_failures,
                    expected.lease_token,
                ),
            )
            if changed.rowcount != 1:
                raise StaleFenceError(f"job lease changed since it was verified for {expected.repo}#{expected.issue}")
            # An issue ownership mismatch rolls the job update back in the same transaction.
            if replacement.lease_token is not None:
                from coordination.claim_state import validate_lease_token

                # An independent issue renewal keeps its token but changes the
                # deadline published with the job. Never overwrite that renewal.
                changed = self._db.execute(
                    "UPDATE issue_claims SET expires_at = ? WHERE repo = ? AND kind = 'issue' AND issue = ? "
                    "AND state = 'held' AND agent = ? AND session = ? AND token = ? AND expires_at = ?",
                    (
                        float(replacement.expires_at),
                        *key,
                        replacement.agent,
                        replacement.session,
                        validate_lease_token(replacement.lease_token),
                        float(expected.expires_at),
                    ),
                )
                if changed.rowcount != 1:
                    raise StaleFenceError(f"issue lease replaced for {replacement.repo}#{replacement.issue}")
            elif (
                self._db.execute(
                    "SELECT 1 FROM issue_claims WHERE repo = ? AND kind = 'issue' AND issue = ? AND state = 'held'",
                    key,
                ).fetchone()
                is not None
            ):
                # A legacy job has no token proving it owns an issue claimed during the remote call.
                raise StaleFenceError(f"unbound job lease for {expected.repo}#{expected.issue}")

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
