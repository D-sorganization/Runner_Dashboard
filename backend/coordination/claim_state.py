"""Durable issue-claim state machine and compare-and-set acquire (#4270).

The serving hub's SQLite row is the authoritative claim. GitHub
``post_agent_lease`` / ``check_agent_claim`` / ``release_agent_lease`` are the
mirror. A failed mirror must not release a row this store already set to held.

This CAS guard is deliberately not the GitHub claims mirror: the freshness-
bearing read model (webhook ingest, reconcile cursor, per-row
source/version/as_of) lives in ``coordination.claims_mirror`` (#4596).

#5278 makes this table self-auditing: every accepted or rejected acquire and
release decision appends one entry to the append-only ``claim_decisions`` log, and
``ClaimStateStore.verify_claim_lineage`` recomputes the epoch invariant from those
entries instead of trusting a flag. A refusal changes no lease state. Creating the
log seeds one ``baseline`` entry per claim row that already exists, so a database
from before this change is audited from the epoch it actually held.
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

from coordination.issue_bounds import require_sqlite_int
from coordination.job_board_rows import JobBoardRows
from coordination.lease_expiry import is_expired

log = logging.getLogger("dashboard.coordination.claim_state")

_SQLITE_BUSY_RETRIES = 8
_SQLITE_BUSY_SLEEP_S = 0.05
_FALLBACK_CAS_RESERVE_TTL_S = 300.0

# #5278: one append-only row per accepted or rejected claim decision, so the
# durable claim table is auditable for its epoch lineage. A rejection is logged
# inside the transaction that refuses it and never changes the claim row.
_CLAIM_DECISIONS_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS claim_decisions ("
    "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
    "  repo TEXT NOT NULL, kind TEXT NOT NULL, issue INTEGER NOT NULL,"
    "  event TEXT NOT NULL, outcome TEXT NOT NULL,"
    "  agent TEXT NOT NULL, session TEXT NOT NULL,"
    "  token INTEGER NOT NULL, predecessor_token INTEGER NOT NULL,"
    "  abandoned_agent TEXT, abandoned_session TEXT, reason TEXT, at REAL NOT NULL"
    ")",
    "CREATE INDEX IF NOT EXISTS claim_decisions_key ON claim_decisions (repo, kind, issue)",
)
_DECISION_INSERT = (
    "INSERT INTO claim_decisions (repo, kind, issue, event, outcome, agent, session, token,"
    " predecessor_token, abandoned_agent, abandoned_session, reason, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_DECISION_COLUMN_NAMES = (
    "event",
    "outcome",
    "agent",
    "session",
    "token",
    "predecessor_token",
    "abandoned_agent",
    "abandoned_session",
    "reason",
    "at",
)
_DECISION_COLUMNS = ", ".join(_DECISION_COLUMN_NAMES)
# A database that predates this log already holds live claim rows whose epochs
# were never logged. On upgrade one ``baseline`` entry per such row records the
# epoch it was holding, so the lineage starts there instead of reporting healthy
# pre-upgrade history as unminted. Seeded once, when the table is created: a log
# deleted afterwards leaves no baseline behind and stays visibly broken.
_BASELINE_INSERT = (
    "INSERT INTO claim_decisions (repo, kind, issue, event, outcome, agent, session, token,"
    " predecessor_token, abandoned_agent, abandoned_session, reason, at)"
    " SELECT repo, kind, issue, 'baseline', 'accepted', agent, session, token, 0, NULL, NULL,"
    " 'pre-upgrade claim row at log creation', ? FROM issue_claims"
)
_BASELINE_EVENT = "baseline"
_MINT_EVENTS = frozenset({"minted", "reclaimed"})
# #5512: accepted holder/hub closures end the epoch; only a mint reopens it.
_CLOSE_EVENTS = frozenset({"released", "force_released"})
_LINEAGE_SCAN_LIMIT = 1000
#: Hard bound on one lineage scan, so a corrupted or hostile log cannot pin memory.
_LINEAGE_MAX_ENTRIES = 100_000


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


def _require_claim_log_limit(limit: object) -> int:
    """Contract: a claim-log page size is a plain ``int`` in ``1..1000`` (#5278), never coerced."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _LINEAGE_SCAN_LIMIT:
        raise ValueError(f"limit must be an int in 1..{_LINEAGE_SCAN_LIMIT}, got {limit!r}")
    return limit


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


@dataclass(frozen=True)
class LineageAudit:
    """Verdict recomputed from the claim log and durable row (#5278).

    ``violations`` is empty exactly when the log satisfies the invariant: one
    accepted mint per predecessor epoch, minted epochs rising by one from the
    lineage's first epoch (1, or one past the baseline a pre-upgrade row was
    seeded with), and each accepted write naming the current epoch. An epoch
    closed by an accepted holder/force release cannot be renewed or closed
    again until a mint starts the next epoch (#5512). The durable row must
    retain the final epoch and its held/unheld state, even after release; a
    baseline-only replay records no prior state to check against. A capped scan
    is incomplete and cannot establish consistency.
    """

    consistent: bool
    violations: tuple[str, ...]
    minted_tokens: tuple[int, ...]
    entry_count: int


def _audit_claim_epochs(
    entries: list[dict[str, Any]],
    durable_token: int | None,
    *,
    capped: bool,
    durable_state: str | None = None,
) -> LineageAudit:
    """Replay in log order. A later mint cannot validate an earlier decision.

    #5512: replay held/unheld state alongside the epoch. An accepted
    ``released``/``force_released`` closes the epoch, so a later accepted
    renewal or second closure naming the same token is a violation even
    though its token still equals the current epoch; only an accepted mint
    (``minted``/``reclaimed``) reopens it, at the next epoch. Rejected
    entries never change the replayed state. A ``baseline`` records no
    prior held/unheld state (``held is None``), so the first accepted
    action after it is taken at face value and the final row state is
    only checked once the replay has reached a known state.
    """
    current = 0
    held: bool | None = None
    minted: list[int] = []
    violations: list[str] = []
    for index, entry in enumerate(entries):
        event = entry["event"]
        accepted = entry["outcome"] == "accepted"
        token, predecessor = int(entry["token"]), int(entry["predecessor_token"])
        if event == _BASELINE_EVENT:
            if index != 0 or not accepted or token <= 0 or predecessor != 0:
                violations.append(f"invalid baseline at decision {index + 1}")
            else:
                current = token
                held = None
            continue
        if not accepted:
            continue
        if predecessor != current:
            violations.append(f"accepted {event} names predecessor {predecessor}, expected {current}")
        if event in _MINT_EVENTS:
            if token != current + 1:
                violations.append(f"minted epochs must rise by one from {current}, got {token}")
            if event == "minted" and held is True:
                violations.append(f"accepted minted names token {token}, epoch already held (current {current})")
            minted.append(token)
            current = token
            held = True
        elif not current or token != current:
            reason = "never minted at this point" if token > current or not current else "superseded"
            violations.append(f"accepted {event} names token {token}, {reason} (current {current})")
        elif event in _CLOSE_EVENTS:
            if held is False:
                violations.append(f"accepted {event} names token {token}, epoch already closed (current {current})")
            else:
                held = False
        elif event == "renewed":
            if held is False:
                violations.append(f"accepted renewed names token {token}, epoch already closed (current {current})")
            else:
                held = True

    if capped:
        violations.append(f"claim log scan stopped at {_LINEAGE_MAX_ENTRIES} entries; the verdict is incomplete")
    elif durable_token is None and current:
        violations.append(f"missing durable claim row for logged token {current}")
    elif durable_token is not None and not current:
        violations.append(f"durable row token {durable_token} was never minted")
    elif durable_token is not None and durable_token != current:
        violations.append(f"durable row token {durable_token} differs from final logged token {current}")
    elif (
        durable_token is not None
        and durable_state is not None
        and durable_state
        not in (
            ClaimState.HELD.value,
            ClaimState.UNHELD.value,
        )
    ):
        violations.append(f"durable row state {durable_state!r} is not held or unheld")
    elif durable_token is not None and held is not None and durable_state is not None:
        expected_state = ClaimState.HELD.value if held else ClaimState.UNHELD.value
        if durable_state != expected_state:
            violations.append(
                f"durable row state {durable_state} contradicts final logged state {expected_state} for token {current}"
            )
    return LineageAudit(
        consistent=not violations,
        violations=tuple(violations),
        minted_tokens=tuple(minted),
        entry_count=len(entries),
    )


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
        self._in_transaction(self._ensure_issue_claims)
        self._create_job_board_tables()
        self._ensure_claim_decisions()

    def _ensure_issue_claims(self) -> None:
        """Inspect and upgrade the schema under the same writer lock.

        Another opener can migrate and mint a PR lease while we wait. Replaying
        a stale migration would copy that lease into the issue key space.
        """
        self._db.execute(f"CREATE TABLE IF NOT EXISTS issue_claims ({self._ISSUE_CLAIMS_COLUMNS})")
        columns = {str(row[1]) for row in self._db.execute("PRAGMA table_info(issue_claims)").fetchall()}
        if "expires_at" not in columns:
            self._db.execute("ALTER TABLE issue_claims ADD COLUMN expires_at REAL")
        if "token" not in columns:
            self._db.execute("ALTER TABLE issue_claims ADD COLUMN token INTEGER NOT NULL DEFAULT 1")
        if "kind" in columns:
            return

        # Every row in the untyped table was an issue claim.
        self._db.execute(f"CREATE TABLE issue_claims_typed ({self._ISSUE_CLAIMS_COLUMNS})")
        self._db.execute(
            "INSERT INTO issue_claims_typed"
            " (repo, kind, issue, agent, session, state, updated_at, expires_at, token)"
            " SELECT repo, 'issue', issue, agent, session, state, updated_at, expires_at, token"
            " FROM issue_claims"
        )
        self._db.execute("DROP TABLE issue_claims")
        self._db.execute("ALTER TABLE issue_claims_typed RENAME TO issue_claims")

    def _ensure_claim_decisions(self) -> None:
        """Create the claim log, seeding one baseline entry per pre-existing claim row (#5278).

        The existence check runs inside the ``BEGIN IMMEDIATE`` transaction
        (and the whole creation retries on a locked database): two processes
        upgrading one pre-#5278 database cannot both observe a missing table
        and seed a second baseline for the same row.
        """

        def create_log() -> None:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                existing = self._execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'claim_decisions'"
                ).fetchone()
                for statement in _CLAIM_DECISIONS_SCHEMA:
                    self._db.execute(statement)
                if existing is None:
                    self._db.execute(_BASELINE_INSERT, (time.time(),))
                self._db.execute("COMMIT")
            except Exception:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

        self._retry(create_log)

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
        return repo.casefold(), normalize_kind(kind), require_sqlite_int(issue, "issue")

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

    def _log(
        self,
        key: tuple[str, str, int],
        event: str,
        outcome: str,
        caller: tuple[str, str],
        token: int,
        prev: tuple[str, str] = ("", ""),
        reason: str = "",
        predecessor: int = 0,
    ) -> None:
        """Append one claim decision inside the caller's open transaction (#5278)."""
        args = (*key, event, outcome, *caller, token, predecessor, *prev, reason, time.time())
        self._db.execute(_DECISION_INSERT, args)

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
        """Atomically mint or renew the lease on ``(repo, kind, issue)`` for one agent+session.

        A fresh key mints epoch 1; a live lease renews idempotently for its own
        agent+session; a released or expired generation is reclaimed only by
        minting ``token + 1``; a live lease of anyone else is refused unchanged.
        Every outcome appends one claim-log entry (#5278). Raises ``ValueError``
        before any write unless *issue* is a positive ``int`` and *kind* is valid.
        """
        repo_key, kind_key, issue_num = self._key(repo, issue, kind)
        key = (repo_key, kind_key, issue_num)
        caller = (agent, session)
        explicit_ttl = reserve_ttl_s is not None
        if explicit_ttl:
            if isinstance(reserve_ttl_s, bool) or not isinstance(reserve_ttl_s, (int, float)):
                raise ValueError(f"reserve_ttl_s must be a finite number > 0, got {reserve_ttl_s!r}")
            ttl = float(reserve_ttl_s)
        else:
            ttl = cas_reserve_ttl_seconds()
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError(f"reserve_ttl_s must be a finite number > 0, got {reserve_ttl_s!r}")

        with self._lock:

            def _mutate() -> AcquireResult:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    # A lock wait or busy retry can outlive the previous epoch.
                    now = time.time()
                    expires = now + ttl
                    if not math.isfinite(expires) or expires <= now:
                        # #5454: at a large clock a tiny TTL rounds back to ``now``
                        # (expiry includes equality), minting an instantly
                        # reclaimable lease — or replacing a live one with a dead
                        # one on renewal. An explicit TTL is refused before any
                        # write; a TTL from the environment keeps the safe
                        # fallback instead.
                        if explicit_ttl:
                            raise ValueError(
                                f"reserve_ttl_s must produce a finite future deadline, got {reserve_ttl_s!r}"
                            )
                        expires = now + _FALLBACK_CAS_RESERVE_TTL_S
                        if not math.isfinite(expires) or expires <= now:
                            raise ValueError(
                                f"reserve_ttl_s must produce a finite future deadline, got {reserve_ttl_s!r}"
                            )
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
                        self._log(key, "minted", "accepted", caller, 1, reason="unclaimed")
                        self._db.execute("COMMIT")
                        return AcquireResult(acquired=True, token=1)
                    state = ClaimState(str(row["state"]))
                    token = int(row["token"])
                    holder_agent, holder_session = str(row["agent"]), str(row["session"])
                    prev = (holder_agent, holder_session)
                    if state == ClaimState.UNHELD:
                        self._db.execute(
                            "UPDATE issue_claims SET agent = ?, session = ?, state = ?, updated_at = ?, "
                            "expires_at = ?, token = token + 1 "
                            "WHERE repo = ? AND kind = ? AND issue = ?",
                            (agent, session, ClaimState.HELD, now, expires, repo_key, kind_key, issue_num),
                        )
                        self._log(key, "reclaimed", "accepted", caller, token + 1, prev, "released", token)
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
                        self._log(key, "renewed", "accepted", caller, token, predecessor=token)
                        self._db.execute("COMMIT")
                        return AcquireResult(acquired=True, renewed=True, token=token)
                    if not is_expired(holder_expires, now=now):
                        self._log(key, "held", "rejected", caller, token, prev, "live lease")
                        self._db.execute("COMMIT")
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
                        self._log(key, "stale_read", "rejected", caller, token, prev, "replaced by a committed write")
                        self._db.execute("COMMIT")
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
                    self._log(key, "reclaimed", "accepted", caller, token + 1, prev, "expired", token)
                    self._db.execute("COMMIT")
                    return AcquireResult(acquired=True, token=token + 1)
                except Exception:
                    self._db.execute("ROLLBACK")
                    raise

            return self._retry(_mutate)

    def release(
        self, repo: str, issue: int, *, agent: str, session: str, kind: str = "issue", token: int | None = None
    ) -> bool:
        """Mark the row unheld for its holder; with ``token``, only while that lease is still current.

        ``False`` when the key is absent or already closed, the row belongs
        to another agent+session, or ``token`` is a superseded epoch. Each of those
        refusals is logged as a rejected decision and changes no lease state
        (#5278).
        """
        expected_token = None if token is None else validate_lease_token(token)
        repo_key, kind_key, issue_num = self._key(repo, issue, kind)
        key = (repo_key, kind_key, issue_num)
        caller = (agent, session)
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
                        self._log(key, "absent", "rejected", caller, 0, reason="no claim row for this key")
                        self._db.execute("COMMIT")
                        return False
                    row_agent, row_session, row_token = str(row["agent"]), str(row["session"]), int(row["token"])
                    prev = (row_agent, row_session)
                    if row_agent != agent or row_session != session:
                        self._log(key, "foreign_holder", "rejected", caller, row_token, prev, "not the holder")
                        self._db.execute("COMMIT")
                        return False
                    if expected_token is not None and row_token != expected_token:
                        self._log(key, "stale_token", "rejected", caller, row_token, prev, f"sent {expected_token}")
                        self._db.execute("COMMIT")
                        return False
                    if not is_legal_transition(ClaimState(row["state"]), ClaimState.UNHELD):
                        self._log(key, "already_released", "rejected", caller, row_token, prev, "epoch already closed")
                        self._db.execute("COMMIT")
                        return False
                    self._db.execute(
                        "UPDATE issue_claims SET state = ?, updated_at = ? WHERE repo = ? AND kind = ? AND issue = ?",
                        (ClaimState.UNHELD, now, repo_key, kind_key, issue_num),
                    )
                    self._log(key, "released", "accepted", caller, row_token, prev, predecessor=row_token)
                    self._db.execute("COMMIT")
                    return True
                except Exception:
                    self._db.execute("ROLLBACK")
                    raise

            return self._retry(_mutate)

    def force_release(
        self,
        repo: str,
        issue: int,
        *,
        actor: str,
        kind: str = "issue",
        expected_agent: str | None = None,
        expected_session: str | None = None,
    ) -> int | None:
        """Hub-side close of the live epoch on one key, logged as a force event (#5278).

        The counterpart of :meth:`release` for the hub itself (reaper sweeps,
        operator cleanup): there is no holder token to fence on, so it closes
        the current epoch and the claim log records the acting ``actor`` and
        the holder being abandoned. Callers that name the holder they mean to
        close pass ``expected_agent``/``expected_session`` (both or neither):
        a live epoch held by anyone else is then refused — logged as a
        rejected force entry and left held — so a stale lane's cleanup can
        never retire its successor's epoch. Returns the closed epoch, or
        ``None`` when nothing was closed — the refusal is logged too, so a
        force event never passes unrecorded. Raises ``ValueError`` unless
        ``actor`` (and any expected holder) is a non-blank single-line string;
        a closed key is never revived.
        """
        if not isinstance(actor, str) or not actor.strip() or not actor.isprintable():
            raise ValueError(f"actor must be a non-blank single-line string, got {actor!r}")
        if (expected_agent is None) != (expected_session is None):
            raise ValueError("expected_agent and expected_session must be given together or not at all")
        for name, expected in (("expected_agent", expected_agent), ("expected_session", expected_session)):
            if expected is not None and (
                not isinstance(expected, str) or not expected.strip() or not expected.isprintable()
            ):
                raise ValueError(f"{name} must be a non-blank single-line string, got {expected!r}")
        repo_key, kind_key, issue_num = self._key(repo, issue, kind)
        key = (repo_key, kind_key, issue_num)
        caller = (actor, "")
        now = time.time()

        with self._lock:

            def _mutate() -> int | None:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    row = self._db.execute(
                        "SELECT agent, session, state, token FROM issue_claims "
                        "WHERE repo = ? AND kind = ? AND issue = ?",
                        (repo_key, kind_key, issue_num),
                    ).fetchone()
                    if row is None or str(row["state"]) == ClaimState.UNHELD:
                        self._log(
                            key,
                            "force_released",
                            "rejected",
                            caller,
                            int(row["token"]) if row is not None else 0,
                            reason="no live epoch to force",
                        )
                        self._db.execute("COMMIT")
                        return None
                    row_agent, row_session, row_token = str(row["agent"]), str(row["session"]), int(row["token"])
                    if expected_agent is not None and (row_agent, row_session) != (expected_agent, expected_session):
                        self._log(
                            key,
                            "force_released",
                            "rejected",
                            caller,
                            row_token,
                            (row_agent, row_session),
                            "expected holder mismatch",
                        )
                        self._db.execute("COMMIT")
                        return None
                    self._db.execute(
                        "UPDATE issue_claims SET state = ?, updated_at = ? WHERE repo = ? AND kind = ? AND issue = ?",
                        (ClaimState.UNHELD, now, repo_key, kind_key, issue_num),
                    )
                    self._log(
                        key,
                        "force_released",
                        "accepted",
                        caller,
                        row_token,
                        (row_agent, row_session),
                        "hub force release",
                        row_token,
                    )
                    self._db.execute("COMMIT")
                    return row_token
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

    def claim_log(self, repo: str, issue: int, *, kind: str = "issue", limit: int = 200) -> list[dict[str, Any]]:
        """Append-only claim decisions for one key, oldest first (#5278).

        One entry per accepted or rejected acquire/release decision on
        ``(repo, kind, issue)``, recording the epoch as read, the epoch the
        decision produced, and the holder a reclaim abandoned.
        """
        key = self._key(repo, issue, kind)
        page = _require_claim_log_limit(limit)
        with self._lock:
            rows = self._execute(
                f"SELECT {_DECISION_COLUMNS} FROM claim_decisions WHERE repo = ? AND kind = ? AND issue = ?"
                " ORDER BY id DESC LIMIT ?",
                (*key, page),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def _claim_log_scan(self, key: tuple[str, str, int], *, page: int) -> tuple[list[dict[str, Any]], bool]:
        """Every decision for one key, oldest first, paged by id (#5278).

        Returns the entries and whether the hard cap cut the scan short. ``page``
        bounds one read, not the history, so a long log is still read whole.
        """
        entries: list[dict[str, Any]] = []
        cursor = 0
        with self._lock:
            while True:
                rows = self._execute(
                    f"SELECT id, {_DECISION_COLUMNS} FROM claim_decisions"
                    " WHERE repo = ? AND kind = ? AND issue = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (*key, cursor, page),
                ).fetchall()
                if not rows:
                    return entries, False
                cursor = int(rows[-1]["id"])
                entries.extend({name: row[name] for name in _DECISION_COLUMN_NAMES} for row in rows)
                if len(entries) > _LINEAGE_MAX_ENTRIES:
                    return entries, True

    def verify_claim_lineage(
        self, repo: str, issue: int, *, kind: str = "issue", limit: int = _LINEAGE_SCAN_LIMIT
    ) -> LineageAudit:
        """Recompute the epoch invariant for one key from its claim log (#5278).

        The verdict is derived here from the stored entries and the live row, so a
        forged or rewritten entry is reported rather than trusted. ``limit`` bounds
        one page of the scan, never the history: the whole log is read, and a scan
        stopped by the hard cap is reported instead of read as clean. The log scan
        and the live-row read run in one read transaction, so a mint by another
        process landing in between cannot fabricate a violation. The audit catches
        mistakes and simple edits; a writer with direct database access can forge
        a consistent log (for example a hand-inserted ``baseline`` row on a wiped
        log), so it is not a tamper-proof record against that writer.
        """
        key = self._key(repo, issue, kind)
        page = _require_claim_log_limit(limit)
        with self._lock:
            self._db.execute("BEGIN")
            try:
                entries, capped = self._claim_log_scan(key, page=page)
                # read() intentionally hides released rows. They still carry the epoch
                # that the next acquisition must advance.
                row = self._execute(
                    "SELECT token, state FROM issue_claims WHERE repo = ? AND kind = ? AND issue = ?", key
                ).fetchone()
            finally:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
        return _audit_claim_epochs(
            entries,
            int(row["token"]) if row is not None else None,
            capped=capped,
            durable_state=str(row["state"]) if row is not None else None,
        )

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
