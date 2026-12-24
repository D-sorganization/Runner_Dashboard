"""Durable issue-claim state machine and compare-and-set acquire (#4270).

The serving hub's SQLite row is the authoritative claim. GitHub
``post_agent_lease`` / ``check_agent_claim`` / ``release_agent_lease`` are the
mirror. A failed mirror must not release a row this store already set to held.

This CAS guard is deliberately not the GitHub claims mirror: the freshness-
bearing read model (webhook ingest, reconcile cursor, per-row
source/version/as_of) lives in ``coordination.claims_mirror`` (#4596).
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from coordination.job_board_rows import JobBoardRows
from coordination.lease_expiry import is_expired

log = logging.getLogger("dashboard.coordination.claim_state")

_SQLITE_BUSY_RETRIES = 8
_SQLITE_BUSY_SLEEP_S = 0.05
_FALLBACK_CAS_RESERVE_TTL_S = 300.0


def _parse_ttl(raw: str | None) -> float | None:
    """Parse a TTL string; ``None`` unless it is a finite number greater than zero."""
    if raw is None or raw.strip() == "":
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


_DEFAULT_CAS_RESERVE_TTL_S = _parse_ttl(os.environ.get("CLAIM_STATE_CAS_TTL_S")) or _FALLBACK_CAS_RESERVE_TTL_S


def cas_reserve_ttl_seconds() -> float:
    """Reservation TTL from the environment; a malformed or non-positive value falls back to 300s."""
    parsed = _parse_ttl(os.environ.get("CLAIM_STATE_CAS_TTL_S"))
    if parsed is not None:
        return parsed
    return _FALLBACK_CAS_RESERVE_TTL_S


_store_lock = threading.Lock()
_store: ClaimStateStore | None = None

#: Lease key spaces (#5301): an issue claim and a PR claim on the same
#: ``repo#number`` are separate holdings and fence independently.
CLAIM_KINDS: frozenset[str] = frozenset({"issue", "pr"})


def normalize_kind(kind: object) -> str:
    """Contract: ``kind`` is ``"issue"`` or ``"pr"`` (case/whitespace tolerant); anything else raises."""
    if isinstance(kind, str) and kind.strip().casefold() in CLAIM_KINDS:
        return kind.strip().casefold()
    raise ValueError(f"lease kind must be one of {sorted(CLAIM_KINDS)}, got {kind!r}")


def _require_positive_int(value: object, name: str) -> int:
    """Contract: a real ``int`` > 0; bool/float/str/NaN/inf are refused, never coerced.

    ``True == 1`` and ``1.0 == 1`` in Python, so an ``int()`` cast would let a
    forged token or issue number match epoch 1 by accident (#5301).
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def validate_lease_token(token: object) -> int:
    """Contract: a lease token is a positive ``int`` epoch (#5301); anything else raises."""
    return _require_positive_int(token, "lease_token")


class ClaimState(StrEnum):
    UNHELD = "unheld"
    HELD = "held"


LEGAL_TRANSITIONS: dict[ClaimState, frozenset[ClaimState]] = {
    ClaimState.UNHELD: frozenset({ClaimState.HELD}),
    ClaimState.HELD: frozenset({ClaimState.UNHELD, ClaimState.HELD}),
}


def is_legal_transition(
    current: ClaimState,
    target: ClaimState,
    *,
    same_holder: bool = False,
) -> bool:
    if current == target and current == ClaimState.HELD:
        return same_holder
    if current == target:
        return False
    allowed = LEGAL_TRANSITIONS.get(current, frozenset())
    return target in allowed


@dataclass(frozen=True)
class ClaimRow:
    repo: str
    issue: int
    agent: str
    session: str
    state: ClaimState
    expires_at: float | None = None
    token: int = 0
    kind: str = "issue"


@dataclass(frozen=True)
class AcquireResult:
    acquired: bool
    holder_agent: str = ""
    holder_session: str = ""
    holder_expires_at: float | None = None
    # True only for a heartbeat on a still-live reservation. A same-holder acquire after
    # expiry starts a new epoch instead (renewed=False), so a stale lane cannot extend it.
    renewed: bool = False
    # Lease epoch, minted in the acquire transaction: a renewal keeps it, every new lease on
    # the issue raises it (#5301). 0 when nothing was acquired.
    token: int = 0


def _default_db_path() -> Path:
    base = Path(os.environ.get("RUNNER_DASHBOARD_CONFIG_DIR", str(Path("~/.config/runner-dashboard").expanduser())))
    return base / "claim_state.sqlite3"


class ClaimStateStore(JobBoardRows):
    """SQLite WAL store: one row per ``repo#kind#issue`` with CAS acquire, plus job-board fences and leases."""

    _ISSUE_CLAIMS_COLUMNS = (
        "  repo TEXT NOT NULL,"
        "  kind TEXT NOT NULL DEFAULT 'issue',"
        "  issue INTEGER NOT NULL,"
        "  agent TEXT NOT NULL,"
        "  session TEXT NOT NULL,"
        "  state TEXT NOT NULL,"
        "  updated_at REAL NOT NULL,"
        "  expires_at REAL,"
        "  token INTEGER NOT NULL DEFAULT 1,"
        "  PRIMARY KEY (repo, kind, issue)"
    )

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.RLock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=30.0)
        self._db.row_factory = sqlite3.Row
        self._execute("PRAGMA busy_timeout=30000")
        self._execute("PRAGMA journal_mode=WAL")
        self._execute(f"CREATE TABLE IF NOT EXISTS issue_claims ({self._ISSUE_CLAIMS_COLUMNS})")
        columns = {str(row[1]) for row in self._execute("PRAGMA table_info(issue_claims)").fetchall()}
        if "expires_at" not in columns:
            self._execute("ALTER TABLE issue_claims ADD COLUMN expires_at REAL")
        if "token" not in columns:
            self._execute("ALTER TABLE issue_claims ADD COLUMN token INTEGER NOT NULL DEFAULT 1")
        if "kind" not in columns:
            self._migrate_issue_claims_key_space()
        self._create_job_board_tables()

    def _migrate_issue_claims_key_space(self) -> None:
        """Re-key a pre-#5301 table onto ``(repo, kind, issue)``; every legacy row was an issue lease."""
        self._execute("BEGIN IMMEDIATE")
        try:
            self._execute(f"CREATE TABLE issue_claims_typed ({self._ISSUE_CLAIMS_COLUMNS})")
            self._execute(
                "INSERT INTO issue_claims_typed"
                " (repo, kind, issue, agent, session, state, updated_at, expires_at, token)"
                " SELECT repo, 'issue', issue, agent, session, state, updated_at, expires_at, token"
                " FROM issue_claims"
            )
            self._execute("DROP TABLE issue_claims")
            self._execute("ALTER TABLE issue_claims_typed RENAME TO issue_claims")
            self._execute("COMMIT")
        except Exception:
            self._execute("ROLLBACK")
            raise

    def _retry(self, operation: Any) -> Any:
        for attempt in range(_SQLITE_BUSY_RETRIES):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == _SQLITE_BUSY_RETRIES - 1:
                    raise
                time.sleep(_SQLITE_BUSY_SLEEP_S * (2**attempt))
        raise AssertionError("unreachable")

    def _execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self._retry(lambda: self._db.execute(sql, parameters))

    @staticmethod
    def _key(repo: str, issue: int, kind: str = "issue") -> tuple[str, str, int]:
        if not isinstance(repo, str) or not repo.strip():
            raise ValueError(f"repo must be a non-empty string, got {repo!r}")
        return repo.casefold(), normalize_kind(kind), _require_positive_int(issue, "issue")

    def read(self, repo: str, issue: int, *, kind: str = "issue") -> ClaimRow | None:
        repo_key, kind_key, issue_num = self._key(repo, issue, kind)
        with self._lock:
            row = self._execute(
                "SELECT repo, kind, issue, agent, session, state, expires_at, updated_at, token "
                "FROM issue_claims WHERE repo = ? AND kind = ? AND issue = ?",
                (repo_key, kind_key, issue_num),
            ).fetchone()
        if row is None or str(row["state"]) == ClaimState.UNHELD:
            return None
        expires_raw = row["expires_at"]
        expires_at = float(expires_raw) if expires_raw is not None else None
        if expires_at is None:
            expires_at = float(row["updated_at"]) + cas_reserve_ttl_seconds()
        return ClaimRow(
            repo=str(row["repo"]),
            issue=int(row["issue"]),
            agent=str(row["agent"]),
            session=str(row["session"]),
            state=ClaimState(str(row["state"])),
            expires_at=expires_at,
            token=int(row["token"]),
            kind=str(row["kind"]),
        )

    @staticmethod
    def _row_expires_at(row: sqlite3.Row, *, now: float) -> float:
        raw = row["expires_at"]
        if raw is not None:
            return float(raw)
        return float(row["updated_at"]) + cas_reserve_ttl_seconds()

    def try_acquire(
        self,
        repo: str,
        issue: int,
        *,
        agent: str,
        session: str,
        kind: str = "issue",
        reserve_ttl_s: float | None = None,
    ) -> AcquireResult:
        repo_key, kind_key, issue_num = self._key(repo, issue, kind)
        now = time.time()
        ttl = cas_reserve_ttl_seconds() if reserve_ttl_s is None else float(reserve_ttl_s)
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError(f"reserve_ttl_s must be a finite number > 0, got {reserve_ttl_s!r}")
        expires = now + ttl

        with self._lock:

            def _mutate() -> AcquireResult:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    row = self._db.execute(
                        "SELECT agent, session, state, expires_at, updated_at, token FROM issue_claims "
                        "WHERE repo = ? AND kind = ? AND issue = ?",
                        (repo_key, kind_key, issue_num),
                    ).fetchone()
                    if row is None:
                        if not is_legal_transition(ClaimState.UNHELD, ClaimState.HELD):
                            raise AssertionError("unheld->held must be legal")
                        self._db.execute(
                            "INSERT INTO issue_claims "
                            "(repo, kind, issue, agent, session, state, updated_at, expires_at, token) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                            (repo_key, kind_key, issue_num, agent, session, ClaimState.HELD, now, expires),
                        )
                        self._db.execute("COMMIT")
                        return AcquireResult(acquired=True, token=1)
                    state = ClaimState(str(row["state"]))
                    token = int(row["token"])
                    holder_agent, holder_session = str(row["agent"]), str(row["session"])
                    if state == ClaimState.UNHELD:
                        self._db.execute(
                            "UPDATE issue_claims SET agent = ?, session = ?, state = ?, updated_at = ?, "
                            "expires_at = ?, token = token + 1 "
                            "WHERE repo = ? AND kind = ? AND issue = ?",
                            (agent, session, ClaimState.HELD, now, expires, repo_key, kind_key, issue_num),
                        )
                        self._db.execute("COMMIT")
                        return AcquireResult(acquired=True, token=token + 1)
                    holder_expires = self._row_expires_at(row, now=now)
                    same_holder = holder_agent == agent and holder_session == session
                    if same_holder and not is_expired(holder_expires, now=now):
                        if not is_legal_transition(ClaimState.HELD, ClaimState.HELD, same_holder=True):
                            raise AssertionError("renewal must be legal")
                        self._db.execute(
                            "UPDATE issue_claims SET updated_at = ?, expires_at = ? "
                            "WHERE repo = ? AND kind = ? AND issue = ?",
                            (now, expires, repo_key, kind_key, issue_num),
                        )
                        self._db.execute("COMMIT")
                        return AcquireResult(acquired=True, renewed=True, token=token)
                    if not is_expired(holder_expires, now=now):
                        self._db.execute("ROLLBACK")
                        return AcquireResult(
                            acquired=False,
                            holder_agent=holder_agent,
                            holder_session=holder_session,
                            holder_expires_at=holder_expires,
                        )
                    cur = self._db.execute(
                        "UPDATE issue_claims SET agent = ?, session = ?, state = ?, updated_at = ?, "
                        "expires_at = ?, token = token + 1 "
                        "WHERE repo = ? AND kind = ? AND issue = ? AND agent = ? AND session = ? AND state = ?",
                        (
                            agent,
                            session,
                            ClaimState.HELD,
                            now,
                            expires,
                            repo_key,
                            kind_key,
                            issue_num,
                            holder_agent,
                            holder_session,
                            ClaimState.HELD,
                        ),
                    )
                    if cur.rowcount != 1:
                        self._db.execute("ROLLBACK")
                        fresh = self._db.execute(
                            "SELECT agent, session, expires_at, updated_at FROM issue_claims "
                            "WHERE repo = ? AND kind = ? AND issue = ?",
                            (repo_key, kind_key, issue_num),
                        ).fetchone()
                        if fresh is None:
                            return AcquireResult(acquired=False)
                        return AcquireResult(
                            acquired=False,
                            holder_agent=str(fresh["agent"]),
                            holder_session=str(fresh["session"]),
                            holder_expires_at=self._row_expires_at(fresh, now=now),
                        )
                    self._db.execute("COMMIT")
                    return AcquireResult(acquired=True, token=token + 1)
                except Exception:
                    self._db.execute("ROLLBACK")
                    raise

            return self._retry(_mutate)

    def release(
        self, repo: str, issue: int, *, agent: str, session: str, kind: str = "issue", token: int | None = None
    ) -> bool:
        """Mark the row unheld for its holder; with ``token``, only while that lease is still current."""
        expected_token = None if token is None else validate_lease_token(token)
        repo_key, kind_key, issue_num = self._key(repo, issue, kind)
        now = time.time()

        with self._lock:

            def _mutate() -> bool:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    row = self._db.execute(
                        "SELECT agent, session, state, token FROM issue_claims "
                        "WHERE repo = ? AND kind = ? AND issue = ?",
                        (repo_key, kind_key, issue_num),
                    ).fetchone()
                    if row is None:
                        self._db.execute("ROLLBACK")
                        return False
                    if str(row["agent"]) != agent or str(row["session"]) != session:
                        self._db.execute("ROLLBACK")
                        return False
                    if expected_token is not None and int(row["token"]) != expected_token:
                        self._db.execute("ROLLBACK")
                        return False
                    self._db.execute(
                        "UPDATE issue_claims SET state = ?, updated_at = ? WHERE repo = ? AND kind = ? AND issue = ?",
                        (ClaimState.UNHELD, now, repo_key, kind_key, issue_num),
                    )
                    self._db.execute("COMMIT")
                    return True
                except Exception:
                    self._db.execute("ROLLBACK")
                    raise

            return self._retry(_mutate)

    def abandon_acquire(
        self, repo: str, issue: int, *, agent: str, session: str, kind: str = "issue", token: int | None = None
    ) -> None:
        """Drop a CAS row after a successful mirror when local bookkeeping could not record it.

        A failed ``post_agent_lease`` is a mirror failure. Call ``keep_authoritative_claim``
        for that case and leave this row held. With ``token``, only the epoch that token
        minted is dropped — a newer epoch that replaced it is left held (#5301).
        """
        self.release(repo, issue, agent=agent, session=session, kind=kind, token=token)

    def close(self) -> None:
        self._db.close()


def get_store() -> ClaimStateStore:
    global _store
    with _store_lock:
        if _store is None:
            override = os.environ.get("CLAIM_STATE_DB")
            path = Path(override).expanduser() if override else _default_db_path()
            _store = ClaimStateStore(path)
        return _store


def reset_claim_state_store() -> None:
    """Forget the singleton and close any open connection (tests)."""
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
        _store = None


def acquire_compare_and_set(repo: str, issue: int, *, agent: str, session: str, kind: str = "issue") -> AcquireResult:
    return get_store().try_acquire(repo, issue, agent=agent, session=session, kind=kind)


def keep_authoritative_claim(repo: str, issue: int, *, agent: str, session: str, exc: BaseException) -> None:
    """Leave the CAS row held. ``exc`` is the GitHub mirror error the caller re-raises."""
    log.warning(
        "GitHub claim mirror failed for %s#%s (%s/%s); SQLite CAS row kept: %s",
        repo,
        issue,
        agent,
        session,
        exc,
    )


def holder_status_from_row(repo: str, issue: int, result: AcquireResult) -> dict[str, Any]:
    """Shape a ``ClaimHeldError``-compatible status dict from a failed CAS."""
    expires_iso: str | None = None
    if result.holder_expires_at is not None:
        expires_iso = dt.datetime.fromtimestamp(result.holder_expires_at, dt.UTC).isoformat()
    return {
        "available": True,
        "held": True,
        "agent": result.holder_agent,
        "session": result.holder_session,
        "reason": f"durable claim held by {result.holder_agent or 'another agent'}",
        "expires_at": expires_iso,
    }
