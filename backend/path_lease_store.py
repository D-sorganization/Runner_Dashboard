"""SQLite WAL-backed TTL path/issue lease store (#3931 S1, #5278).

Clean-room: built from public docs/behavior descriptions only (no source read
or copied from any external project). Gives a fast, local, atomic lease
primitive keyed by ``(repo, scope)`` (a path glob or ``issue:<n>``), with a
TTL -- separate from the slower GitHub-issue lease wrapped by
``backend/coordination/claims.py``. Used by Cursor dispatch's pre-launch/
pre-publish re-check hook (S2); WAL pattern mirrors ``runner_lease_sqlite``.

#5278 makes this the single shared claim table of the lane-lease contract:
one persistent row per ``(repo, scope)`` -- never deleted, expiry derived on
read -- a monotonic per-key ``epoch`` raised only by a minting claim, and an
append-only ``path_lease_log`` with one entry per accepted or rejected claim
decision. Refused renewals and releases name the submitted generation when
the ID is known. Unknown IDs have no attributable key and leave no entry.
A mint is a compare-and-set on the row's epoch (``expect_epoch``)
and a live lease is fenced by ``(owner, run_id)``, so a stale read cannot
double-claim and two lanes of one holder cannot both hold the same key. The
``run_id`` must match exactly: a lease minted without one (legacy caller) is
refused to a caller presenting one, and the reverse, until release or expiry.
"""

from __future__ import annotations

import math
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar

from coordination.issue_bounds import MAX_SQLITE_INTEGER, require_sqlite_int
from coordination.lease_expiry import is_expired, portable_lease_seconds

_SQLITE_BUSY_RETRIES = 8
_SQLITE_BUSY_SLEEP_S = 0.05
_T = TypeVar("_T")
_COLUMNS = "lease_id, repo, scope, owner, acquired_at, expires_at, epoch"
_FULL_COLUMNS = f"{_COLUMNS}, run_id, state"
# GitHub names are ASCII case-insensitive. A path scope may be case-sensitive.
_KEY = "repo = ? COLLATE NOCASE AND scope = ?"
_LOG_COLUMNS = "event, outcome, owner, lease_id, epoch, reason, abandoned_lease_id, at"

# #5278 fence columns. ALTER (not CREATE) migrates pre-#5278 databases in
# place: SQLite backfills existing rows with the DEFAULT, so a legacy live
# lease lands at epoch 1 / state 'held' and its lineage can never rewind.
_EPOCH_COLUMN = "epoch INTEGER NOT NULL DEFAULT 1 CHECK (typeof(epoch) = 'integer' AND epoch >= 1)"
_MIGRATIONS = (
    f"ALTER TABLE path_leases ADD COLUMN {_EPOCH_COLUMN}",
    "ALTER TABLE path_leases ADD COLUMN run_id TEXT",
    "ALTER TABLE path_leases ADD COLUMN state TEXT NOT NULL DEFAULT 'held'",
)


def default_path_lease_db_path() -> Path:
    override = os.environ.get("DASHBOARD_PATH_LEASE_DB_PATH", "").strip()
    return (
        Path(override).expanduser()
        if override
        else Path(os.environ.get("DASHBOARD_STATE_DIR", "state")) / "path_leases.sqlite3"
    )


class LeaseConflictError(RuntimeError):
    """Another owner holds the lease, or the caller's lease id/ownership is stale."""


class InvalidLeaseInputError(ValueError):
    """A caller supplied an invalid lease argument."""


class _AmbiguousRepoError(LeaseConflictError):
    """Legacy case aliases have separate rows and require a logged rejection."""


def _require_text(field: str, value: str) -> None:
    """A claim-key/identity text field is a non-blank ``str``; anything else raises before any write."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidLeaseInputError(f"{field} must be a non-blank string, got {value!r}")
    path = value.replace("\\", "/")
    if path.startswith("/") or ".." in path.split("/") or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise InvalidLeaseInputError(f"invalid {field}")


def _require_positive_ttl(ttl_seconds: float) -> None:
    """Refuse a TTL that would write an already-dead lease and still report a win."""
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
        raise InvalidLeaseInputError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")
    try:
        finite = math.isfinite(ttl_seconds)
    except OverflowError:  # huge int: unrepresentable as float, so not finite here
        finite = False
    if not finite or not 0 < ttl_seconds <= MAX_SQLITE_INTEGER:
        raise InvalidLeaseInputError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")


def _lease_deadline(now: float, ttl_seconds: float) -> float:
    """A positive TTL must advance the transaction clock even after float rounding."""
    if portable_lease_seconds(now) is None:
        raise InvalidLeaseInputError("ttl_seconds requires a valid UTC clock")
    deadline = now + ttl_seconds
    if portable_lease_seconds(deadline) is None or deadline <= now:
        raise InvalidLeaseInputError("ttl_seconds must produce a finite deadline after the current time")
    return deadline


def _require_expect_epoch(expect_epoch: int | None) -> None:
    """Only an absent key can have expected epoch zero."""
    if expect_epoch is None or (type(expect_epoch) is int and expect_epoch == 0):
        return
    try:
        require_sqlite_int(expect_epoch, "expect_epoch")
    except ValueError as exc:
        raise InvalidLeaseInputError(str(exc)) from exc


def _is_held(row: tuple[Any, ...]) -> bool:
    """Validate the stored state and numeric deadline before deciding ownership."""
    state, expires_at = row[8], row[5]
    if state not in ("held", "released"):
        raise LeaseConflictError("invalid stored path lease state")
    if portable_lease_seconds(row[4]) is None:
        raise LeaseConflictError("invalid stored path lease acquired_at")
    if portable_lease_seconds(expires_at) is None:
        raise LeaseConflictError("invalid stored path lease expires_at")
    return state == "held"


def _stored_epoch(value: object, *, reclaimed: bool = False) -> int:
    """Reject corrupt evidence as a conflict before using it for fencing or arithmetic."""
    try:
        epoch = require_sqlite_int(value, "epoch")
    except ValueError as exc:
        raise LeaseConflictError("invalid stored path lease epoch") from exc
    if reclaimed and epoch == 1:
        raise LeaseConflictError("invalid reclaim epoch")
    return epoch


def _require_claim_log_limit(limit: int) -> None:
    """A claim-log page size is a plain ``int`` in ``1..1000``; anything else raises."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise InvalidLeaseInputError(f"limit must be an int in 1..1000, got {limit!r}")


def _require_run_id(run_id: str | None) -> None:
    """A run identity is ``None`` (legacy caller) or a non-blank string."""
    if run_id is None:
        return
    if not isinstance(run_id, str) or not run_id.strip():
        raise InvalidLeaseInputError(f"run_id must be None or a non-blank string, got {run_id!r}")


@dataclass(frozen=True)
class PathLeaseRecord:
    lease_id: str
    repo: str
    scope: str
    owner: str
    acquired_at: float
    expires_at: float
    epoch: int = 1
    run_id: str | None = None


class PathLeaseStore:
    """SQLite WAL-backed lease store for ``(repo, scope)`` TTL leases."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # BEGIN IMMEDIATE fences other connections. Threads on this connection
        # share transaction state, so reads and writes must take the same lock.
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=30.0)
        self._execute("PRAGMA busy_timeout=30000")
        self._execute("PRAGMA journal_mode=WAL")
        self._execute(
            "CREATE TABLE IF NOT EXISTS path_leases ("
            "  lease_id TEXT PRIMARY KEY, repo TEXT NOT NULL, scope TEXT NOT NULL, owner TEXT NOT NULL,"
            "  acquired_at REAL NOT NULL, expires_at REAL NOT NULL,"
            f"  {_EPOCH_COLUMN}, run_id TEXT, state TEXT NOT NULL DEFAULT 'held',"
            "  UNIQUE (repo, scope)"
            ")"
        )
        for statement in _MIGRATIONS:
            try:
                self._execute(statement)
            except sqlite3.OperationalError as exc:  # already migrated (duplicate column)
                if "duplicate column" not in str(exc).lower():
                    raise
        self._execute(
            "CREATE TABLE IF NOT EXISTS path_lease_log ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, scope TEXT NOT NULL,"
            "  event TEXT NOT NULL, outcome TEXT NOT NULL, owner TEXT, lease_id TEXT, epoch INTEGER,"
            "  reason TEXT, abandoned_lease_id TEXT, at REAL NOT NULL"
            ")"
        )
        self._execute(
            "CREATE INDEX IF NOT EXISTS path_lease_log_predecessor ON path_lease_log(abandoned_lease_id)"
            " WHERE abandoned_lease_id IS NOT NULL"
        )

        self._execute("CREATE INDEX IF NOT EXISTS path_lease_key ON path_leases(repo COLLATE NOCASE, scope)")
        self._execute("CREATE INDEX IF NOT EXISTS path_lease_history ON path_lease_log(repo COLLATE NOCASE, scope, id)")

    # -- low-level helpers ---------------------------------------------------

    def _retry_sqlite_busy(self, operation: Callable[[], _T]) -> _T:
        for attempt in range(_SQLITE_BUSY_RETRIES):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == _SQLITE_BUSY_RETRIES - 1:
                    raise
                time.sleep(_SQLITE_BUSY_SLEEP_S * (2**attempt))
        raise AssertionError("unreachable")

    def _execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self._retry_sqlite_busy(lambda: self._db.execute(sql, parameters))

    def _in_transaction(self, body: Callable[[], _T], *, read_only: bool = False) -> _T:
        """Take a writer lock before decisions, or a deferred snapshot for a read-only check."""

        def _run() -> _T:
            # Cancellation can surface as BEGIN returns with the writer lock.
            # A refused nested BEGIN must leave the caller's transaction alone.
            already_in_transaction = self._db.in_transaction
            try:
                self._db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
                result = body()
                self._db.execute("COMMIT")
                return result
            except BaseException:
                if not already_in_transaction and self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

        with self._lock:
            return self._retry_sqlite_busy(_run)

    @staticmethod
    def _row_to_record(row: tuple[Any, ...]) -> PathLeaseRecord:
        run_id = row[7] if len(row) > 7 else None
        return PathLeaseRecord(row[0], row[1], row[2], row[3], row[4], row[5], _stored_epoch(row[6]), run_id)

    def _log(
        self,
        repo: str,
        scope: str,
        event: str,
        outcome: str,
        owner: str | None,
        lease_id: str | None,
        epoch: int | None,
        reason: str | None = None,
        abandoned_lease_id: str | None = None,
    ) -> None:
        """Append one claim-log entry inside the caller's open transaction (#5278)."""
        self._db.execute(
            "INSERT INTO path_lease_log (repo, scope, event, outcome, owner, lease_id, epoch, reason,"
            " abandoned_lease_id, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (repo, scope, event, outcome, owner, lease_id, epoch, reason, abandoned_lease_id, time.time()),
        )

    def _log_superseded(self, lease_id: str, owner: str, operation: str) -> None:
        """Recover the submitted generation from the reclaim that replaced it."""
        # A reclaim records the replaced ID and raises its epoch by exactly one.
        # Never infer a key from the caller or the current holder for an unknown ID.
        matches = self._db.execute(
            "SELECT repo, scope, epoch FROM path_lease_log"
            " WHERE abandoned_lease_id = ? AND event = 'reclaimed' AND outcome = 'accepted' LIMIT 2",
            (lease_id,),
        ).fetchall()
        if not matches:
            return
        if len(matches) > 1:
            raise LeaseConflictError("multiple path lease successors")
        repo, scope, successor = matches[0]
        try:
            _require_text("repo", repo)
            _require_text("scope", scope)
        except ValueError as exc:
            raise LeaseConflictError("invalid path lease successor key") from exc
        epoch = _stored_epoch(successor, reclaimed=True) - 1
        self._lookup(repo, scope)
        self._log(repo, scope, operation, "rejected", owner, lease_id, epoch, "stale_token")

    # -- reads ----------------------------------------------------------------

    def prune_expired(self) -> None:
        """Compatibility no-op. Reads derive expiry and retain every generation's lineage (#5278)."""

    def _active_record(self, row: tuple[Any, ...], now: float) -> PathLeaseRecord | None:
        """A vacant key still needs a valid generation for its next claim."""
        record = self._row_to_record(row)
        if not _is_held(row) or is_expired(record.expires_at, now=now):
            return None
        return record

    def read_all(self) -> list[PathLeaseRecord]:
        """Return active leases only after validating every retained generation."""

        def snapshot() -> list[PathLeaseRecord]:
            missing = self._execute(
                "SELECT 1 FROM path_lease_log AS l WHERE outcome IS NOT 'rejected' AND NOT EXISTS"
                " (SELECT 1 FROM path_leases AS p WHERE p.repo = l.repo COLLATE NOCASE AND p.scope = l.scope) LIMIT 1"
            ).fetchone()
            if missing:
                raise LeaseConflictError("missing path lease for accepted history")
            now = time.time()
            active = []
            with closing(self._execute(f"SELECT {_FULL_COLUMNS} FROM path_leases")) as rows:
                for row in rows:
                    self._verify_token(row, allow_collision=True)
                    if (record := self._active_record(row, now)) is not None:
                        active.append(record)
            return active

        return self._in_transaction(snapshot, read_only=True)

    def _verify_history(self, repo: str, scope: str, row: tuple[Any, ...] | None, *, collision: bool = False) -> None:
        """Compare against the last decision in the caller's transaction, ignoring only explicit rejections."""
        sql = f"SELECT event, outcome, owner, lease_id, epoch FROM path_lease_log WHERE {_KEY}"
        sql += " AND outcome IS NOT 'rejected'"
        params: tuple[Any, ...] = (repo, scope)
        if collision and row is not None:
            sql += " AND lease_id = ?"
            params += (row[0],)
        latest = self._execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone()
        if row is None:
            if latest is not None:
                raise LeaseConflictError(f"missing path lease for accepted history at {repo}:{scope}")
            return
        held = _is_held(row)
        epoch = _stored_epoch(row[6])
        if latest is None:
            if epoch != 1:
                raise LeaseConflictError("missing path lease epoch history")
            return
        event, outcome, owner, token, logged_epoch = latest
        expected = ("minted", "reclaimed", "renewed") if held else ("released",)
        if (
            outcome != "accepted"
            or event not in expected
            or _stored_epoch(logged_epoch, reclaimed=event == "reclaimed") != epoch
            or (owner, token) != (row[3], row[0])
        ):
            raise LeaseConflictError("path lease contradicts accepted history")

    def _verify_token(self, row: tuple[Any, ...], *, allow_collision: bool) -> None:
        """Only enumeration and holder release may address legacy case collisions by token."""
        repo, scope = row[1:3]
        collision = (
            self._execute(
                f"SELECT 1 FROM path_leases WHERE {_KEY} AND lease_id != ? LIMIT 1", (repo, scope, row[0])
            ).fetchone()
            is not None
        )
        if collision and not allow_collision:
            raise _AmbiguousRepoError(f"ambiguous_repo: multiple path leases for {repo}:{scope}")
        self._verify_history(repo, scope, row, collision=collision)

    def _lookup(self, repo: str, scope: str) -> tuple[Any, ...] | None:
        """Under the caller's lock, never choose between colliding legacy histories."""
        rows = self._execute(f"SELECT {_FULL_COLUMNS} FROM path_leases WHERE {_KEY} LIMIT 2", (repo, scope)).fetchall()
        if len(rows) > 1:
            raise _AmbiguousRepoError(f"ambiguous_repo: multiple path leases for {repo}:{scope}")
        row = rows[0] if rows else None
        self._verify_history(repo, scope, row)
        return row

    def check(self, repo: str, scope: str) -> PathLeaseRecord | None:
        """Return the live lease or None. Refuse ambiguous keys and unknown states."""
        _require_text("repo", repo)
        _require_text("scope", scope)
        # A concurrent first mint must not appear between the row and history reads.
        raw = self._in_transaction(lambda: self._lookup(repo, scope), read_only=True)
        return None if raw is None else self._active_record(raw, time.time())

    def claim_log(self, repo: str, scope: str, *, limit: int = 200) -> list[dict[str, Any]]:
        """Append-only claim-log entries for one key, oldest first (#5278)."""
        _require_text("repo", repo)
        _require_text("scope", scope)
        _require_claim_log_limit(limit)
        with self._lock:
            rows = self._execute(
                f"SELECT {_LOG_COLUMNS} FROM path_lease_log WHERE {_KEY} ORDER BY id DESC LIMIT ?",
                (repo, scope, limit),
            ).fetchall()
        keys = [name.strip() for name in _LOG_COLUMNS.split(",")]
        entries = [dict(zip(keys, row, strict=True)) for row in reversed(rows)]
        for entry in entries:
            epoch = entry["epoch"]
            if entry["outcome"] == "rejected":
                if entry["event"] == "stale_read" and type(epoch) is int and epoch == 0:
                    continue
                if entry["reason"] == "ambiguous_repo" and epoch is None:
                    continue
            _stored_epoch(epoch, reclaimed=entry["event"] == "reclaimed")
        return entries

    # -- writes ----------------------------------------------------------------

    def acquire(
        self,
        repo: str,
        scope: str,
        owner: str,
        ttl_seconds: float,
        *,
        run_id: str | None = None,
        expect_epoch: int | None = None,
    ) -> PathLeaseRecord:
        """Atomically mint or renew the lease on ``(repo, scope)`` for *owner*.

        Only matching owner and run IDs renew a live generation. Reclaim after
        expiry or release mints a fresh ID at the next epoch. A stale expected
        epoch rejects the claim. Each decision is logged, but an invalid stored
        state or epoch raises LeaseConflictError before any decision.

        Raises ``ValueError``, writing nothing, unless *repo*/*scope*/*owner*
        are non-blank strings, *ttl_seconds* yields a finite future deadline, and
        *run_id*/*expect_epoch* satisfy their contracts.
        """
        _require_text("repo", repo)
        _require_text("scope", scope)
        _require_text("owner", owner)
        _require_positive_ttl(ttl_seconds)
        _require_run_id(run_id)
        _require_expect_epoch(expect_epoch)
        requested_repo = repo

        def _body() -> tuple[str, PathLeaseRecord | None]:
            now = time.time()
            expires_at = _lease_deadline(now, ttl_seconds)
            try:
                raw = self._lookup(requested_repo, scope)
            except _AmbiguousRepoError as exc:
                self._log(requested_repo, scope, "acquire", "rejected", owner, None, None, "ambiguous_repo")
                return str(exc), None
            # Reclaim and audit the original key without rewriting historical rows.
            repo = raw[1] if raw is not None else requested_repo
            held = raw is not None and _is_held(raw)
            epoch = _stored_epoch(raw[6]) if raw is not None else 0

            if expect_epoch is not None and expect_epoch != epoch:
                self._log(repo, scope, "stale_read", "rejected", owner, None, epoch, f"expect_epoch={expect_epoch}")
                return (
                    f"stale_read: {repo}:{scope} row epoch is {epoch}, not the presented {expect_epoch} (no write)",
                    None,
                )
            if raw is not None and held and not is_expired(raw[5], now=now):
                held_by, held_run = str(raw[3]), raw[7]
                if held_by != owner:
                    self._log(repo, scope, "conflicting_owner", "rejected", owner, raw[0], epoch)
                    return (f"{repo}:{scope} is already leased by {held_by!r}", None)
                if held_run != run_id:
                    self._log(
                        repo,
                        scope,
                        "held",
                        "rejected",
                        owner,
                        raw[0],
                        epoch,
                        f"live lease is run {held_run!r}, not {run_id!r}",
                    )
                    return (f"{repo}:{scope} is already leased by {owner!r} under a different live run (held)", None)
                self._db.execute(
                    "UPDATE path_leases SET expires_at = ? WHERE lease_id = ?",
                    (expires_at, raw[0]),
                )
                self._log(repo, scope, "renewed", "accepted", owner, raw[0], epoch)
                return ("", PathLeaseRecord(raw[0], repo, scope, owner, raw[4], expires_at, epoch, held_run))

            if epoch == MAX_SQLITE_INTEGER:
                raise LeaseConflictError("path lease epoch exhausted")
            event = "minted" if raw is None else "reclaimed"
            reason = None if raw is None else ("expired" if held else "released")
            lease_id, new_epoch = str(uuid.uuid4()), epoch + 1
            if raw is None:
                self._db.execute(
                    "INSERT INTO path_leases (lease_id, repo, scope, owner, acquired_at, expires_at, epoch,"
                    " run_id, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'held')",
                    (lease_id, repo, scope, owner, now, expires_at, new_epoch, run_id),
                )
            else:
                self._db.execute(
                    "UPDATE path_leases SET lease_id = ?, owner = ?, acquired_at = ?, expires_at = ?, epoch = ?,"
                    " run_id = ?, state = 'held' WHERE repo = ? AND scope = ?",
                    (lease_id, owner, now, expires_at, new_epoch, run_id, repo, scope),
                )
            self._log(
                repo,
                scope,
                event,
                "accepted",
                owner,
                lease_id,
                new_epoch,
                reason,
                raw[0] if raw is not None else None,
            )
            return ("", PathLeaseRecord(lease_id, repo, scope, owner, now, expires_at, new_epoch, run_id))

        return self._commit_decision(_body)

    def _commit_decision(self, decide: Callable[[], tuple[str, PathLeaseRecord | None]]) -> PathLeaseRecord:
        """Commit the audit event before surfacing a refusal. Storage errors still roll back."""
        message, record = self._in_transaction(decide)
        if record is None:
            raise LeaseConflictError(message)
        return record

    def _update_lease(self, lease_id: str, owner: str, ttl_seconds: float | None) -> PathLeaseRecord:
        """Renew for a validated TTL or release when no TTL is supplied."""
        operation = "release" if ttl_seconds is None else "renew"

        def _body() -> tuple[str, PathLeaseRecord | None]:
            now = time.time()
            deadline = None if ttl_seconds is None else _lease_deadline(now, ttl_seconds)
            raw = self._db.execute(
                f"SELECT {_FULL_COLUMNS} FROM path_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if raw is None:
                self._log_superseded(lease_id, owner, operation)
                return f"no lease with id {lease_id!r}", None

            rec = self._row_to_record(raw)
            try:
                self._verify_token(raw, allow_collision=deadline is None)
            except _AmbiguousRepoError as exc:
                self._log(rec.repo, rec.scope, operation, "rejected", owner, lease_id, rec.epoch, "ambiguous_repo")
                return str(exc), None
            held = _is_held(raw)
            reason = None
            if rec.owner != owner:
                reason = "conflicting_owner"
            elif not held:
                reason = "released"
            elif deadline is not None and is_expired(rec.expires_at, now=now):
                reason = "lease_expired"

            if reason is not None:
                self._log(rec.repo, rec.scope, operation, "rejected", owner, lease_id, rec.epoch, reason)
                return f"lease {lease_id!r} is not held by {owner!r}", None

            if deadline is None:
                self._db.execute("UPDATE path_leases SET state = 'released' WHERE lease_id = ?", (lease_id,))
                event = "released"
            else:
                # A token can retire its own row even if a legacy writer created
                # an alias. Extending a grant requires an unambiguous key.
                self._db.execute("UPDATE path_leases SET expires_at = ? WHERE lease_id = ?", (deadline, lease_id))
                rec = replace(rec, expires_at=deadline)
                event = "renewed"
            self._log(rec.repo, rec.scope, event, "accepted", owner, lease_id, rec.epoch)
            return "", rec

        return self._commit_decision(_body)

    def renew(self, lease_id: str, owner: str, ttl_seconds: float) -> PathLeaseRecord:
        """Extend the current generation's TTL, its epoch unchanged.

        Raises ``LeaseConflictError`` if the lease id is missing, expired,
        released, superseded, or held by a different owner, and ``ValueError``
        unless *ttl_seconds* yields a finite future deadline.
        """
        _require_text("lease_id", lease_id)
        _require_text("owner", owner)
        _require_positive_ttl(ttl_seconds)
        return self._update_lease(lease_id, owner, ttl_seconds)

    def release(self, lease_id: str, owner: str) -> None:
        """End the current generation, keeping the row for its epoch lineage.

        Raises ``LeaseConflictError`` if the lease id is missing, already
        released/superseded, or held by a different owner (an
        expired-but-current generation may still be released).
        """
        _require_text("lease_id", lease_id)
        _require_text("owner", owner)
        self._update_lease(lease_id, owner, None)

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._db.close()
