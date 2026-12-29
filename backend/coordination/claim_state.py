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
from coordination.lease_expiry import is_expired, portable_lease_seconds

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


_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def _utc_deadline(seconds: object) -> dt.datetime | None:
    """Avoid platform-specific gmtime limits when building the holder response."""
    value = portable_lease_seconds(seconds)
    return None if value is None else _EPOCH + dt.timedelta(seconds=value)


def _reservation_deadline(start: float, ttl: float, *, explicit: bool) -> float:
    """Only configuration may fall back when the ISO timestamp would not advance."""
    origin = _utc_deadline(start)
    if origin is not None:
        for duration in (ttl,) if explicit else (ttl, _FALLBACK_CAS_RESERVE_TTL_S):
            if duration < 1e-6:
                continue
            deadline = start + duration
            instant = _utc_deadline(deadline)
            if instant is not None and instant > origin:
                return deadline
    raise ValueError(f"reserve_ttl_s must produce a finite future deadline representable in UTC, got {ttl!r}")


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


class InvalidLeaseTokenError(ValueError):
    """The supplied epoch cannot represent a durable lease token."""


def validate_lease_token(token: object) -> int:
    """Require a positive SQLite INTEGER epoch, without coercion (#5301)."""
    try:
        return require_sqlite_int(token, "lease_token")
    except ValueError as exc:
        raise InvalidLeaseTokenError(str(exc)) from exc


class ClaimInputValidationError(ValueError):
    """A caller-supplied claim input is malformed (#5601).

    ``code`` names the rejected class (``"INVALID_KEY"``,
    ``"CYCLIC_OR_DEEP_PAYLOAD"``) so a caller can branch without parsing the
    message. Subclasses ``ValueError`` so existing callers keep working.
    """

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


class ClaimStateIntegrityError(RuntimeError):
    """The durable claim row contradicts the accepted decision history (#5601).

    Raised instead of minting token 1 again when a partial restore lost the
    ``issue_claims`` row for a key whose log already records an accepted epoch.
    """

    def __init__(self, code: str, key: tuple[str, str, int], last_accepted_token: int | None) -> None:
        self.code = code
        self.key = key
        self.last_accepted_token = last_accepted_token
        super().__init__(
            f"{code}: no durable claim row for {key[0]} {key[1]}#{key[2]}"
            f" but the decision log holds an accepted epoch (last token {last_accepted_token})"
        )


#: Depth bound for caller metadata; deeper nesting is refused, not traversed.
_MAX_PAYLOAD_DEPTH = 16
_CONTAINER_TYPES = (dict, list, tuple, set, frozenset)


def _payload_children(value: Any) -> Any:
    """Yield every value reachable in one step from a supported container."""
    if isinstance(value, dict):
        for item in value.items():
            yield item[0]
            yield item[1]
    else:
        yield from value


def _guard_acyclic_payload(obj: Any, *, max_depth: int = _MAX_PAYLOAD_DEPTH) -> None:
    """DbC: metadata is a finite, acyclic structure no deeper than ``max_depth``.

    Iterative DFS keeps an id() set of the active ancestors, so a self-reference
    is a clean refusal instead of a ``RecursionError``, and a shared (diamond)
    reference is not mistaken for a cycle.
    """
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        raise ClaimInputValidationError(
            "CYCLIC_OR_DEEP_PAYLOAD", f"max_depth must be a positive int, got {max_depth!r}"
        )
    stack: list[tuple[Any, int, frozenset[int]]] = [(obj, 0, frozenset())]
    while stack:
        value, depth, ancestors = stack.pop()
        if not isinstance(value, _CONTAINER_TYPES):
            continue
        if id(value) in ancestors:
            raise ClaimInputValidationError("CYCLIC_OR_DEEP_PAYLOAD", "metadata payload is cyclic")
        if depth >= max_depth:
            raise ClaimInputValidationError("CYCLIC_OR_DEEP_PAYLOAD", f"metadata payload is deeper than {max_depth}")
        child_ancestors = ancestors | {id(value)}
        for child in _payload_children(value):
            stack.append((child, depth + 1, child_ancestors))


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
    seeded with), and each accepted write naming an open current epoch. The
    durable row must retain the final epoch and its last known state, even
    after release. A capped scan is incomplete and cannot establish consistency.
    """

    consistent: bool
    violations: tuple[str, ...]
    minted_tokens: tuple[int, ...]
    entry_count: int


def _decision_epoch(value: object, *, allow_zero: bool) -> int:
    """Only a missing epoch can use the integer zero sentinel in the log."""
    if allow_zero and type(value) is int and value == 0:
        return 0
    return validate_lease_token(value)


def _durable_claim_violation(row: sqlite3.Row | None, current: int, state: ClaimState | None) -> str | None:
    """Compare the retained claim against a complete replay, including closed epochs."""
    if row is None:
        return f"missing durable claim row for logged token {current}" if current else None
    try:
        token = validate_lease_token(row["token"])
    except InvalidLeaseTokenError:
        return "invalid durable row token"
    if not current:
        return f"durable row token {token} was never minted"
    if token != current:
        return f"durable row token {token} differs from final logged token {current}"
    if state is not None and row["state"] != state:
        return f"durable row state differs from logged {state} state for epoch {current}"
    return None


def _audit_claim_epochs(entries: list[dict[str, Any]], row: sqlite3.Row | None, *, capped: bool) -> LineageAudit:
    """Replay in log order. A later mint cannot validate an earlier decision."""
    current = 0
    # The migration baseline names the epoch but never recorded whether it was held.
    state: ClaimState | None = None
    minted: list[int] = []
    violations: list[str] = []
    for index, entry in enumerate(entries):
        event = entry["event"]
        accepted = entry["outcome"] == "accepted"
        try:
            token = _decision_epoch(entry["token"], allow_zero=not accepted and current == 0)
            predecessor = _decision_epoch(entry["predecessor_token"], allow_zero=True)
        except InvalidLeaseTokenError:
            violations.append(f"invalid token or predecessor at decision {index + 1}")
            continue
        if event == _BASELINE_EVENT:
            if index != 0 or not accepted or predecessor != 0:
                violations.append(f"invalid baseline at decision {index + 1}")
            else:
                current = token
            continue
        if not accepted:
            continue
        if predecessor != current:
            violations.append(f"accepted {event} names predecessor {predecessor}, expected {current}")
        if event in _MINT_EVENTS:
            if token != current + 1:
                violations.append(f"minted epochs must rise by one from {current}, got {token}")
            minted.append(token)
            current = token
            state = ClaimState.HELD
        elif not current or token != current:
            reason = "never minted at this point" if token > current or not current else "superseded"
            violations.append(f"accepted {event} names token {token}, {reason} (current {current})")
        elif state == ClaimState.UNHELD:
            violations.append(f"accepted {event} on closed epoch {current}")
        elif event in {"released", "force_released"}:
            state = ClaimState.UNHELD
        elif event == "renewed":
            state = ClaimState.HELD

    if capped:
        violations.append(f"claim log scan stopped at {_LINEAGE_MAX_ENTRIES} entries; the verdict is incomplete")
    elif violation := _durable_claim_violation(row, current, state):
        violations.append(violation)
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
    """SQLite WAL store: one row per ``repo#kind#issue`` with CAS acquire, plus job-board fences and leases.

    Claim operations raise InvalidLeaseTokenError before using a malformed
    stored epoch. The read-only lineage audit reports it as a violation.
    """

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
            existing = self._execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'claim_decisions'"
            ).fetchone()
            for statement in _CLAIM_DECISIONS_SCHEMA:
                self._db.execute(statement)
            if existing is None:
                self._db.execute(_BASELINE_INSERT, (time.time(),))

        self._in_transaction(create_log)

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
        """Contract: a key is a non-blank printable ``repo`` text, a known kind and a positive int id."""
        if not isinstance(repo, str):
            raise ClaimInputValidationError("INVALID_KEY", f"repo must be a string, got {repo!r}")
        if not repo.strip():
            raise ClaimInputValidationError("INVALID_KEY", f"repo must be non-blank, got {repo!r}")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in repo):
            raise ClaimInputValidationError("INVALID_KEY", f"repo must not contain control characters, got {repo!r}")
        return repo.casefold(), normalize_kind(kind), require_sqlite_int(issue, "issue")

    def _accepted_history(self, key: tuple[str, str, int]) -> int | None:
        """Last accepted epoch in the decision log for ``key``, or None when it never accepted one (#5601).

        Only an explicit ``rejected`` row proves an attempt minted nothing. A
        corrupt or ambiguous outcome (case drift, NULL) counts as accepted, so
        unreadable history fails closed instead of admitting a fresh token 1.
        """
        row = self._execute(
            "SELECT MAX(token), COUNT(*) FROM claim_decisions"
            " WHERE repo = ? AND kind = ? AND issue = ? AND lower(coalesce(outcome, '')) != 'rejected'",
            key,
        ).fetchone()
        if row is None or not row[1]:
            return None
        return int(row[0] or 0)

    def _refuse_missing_row_with_history(self, key: tuple[str, str, int]) -> None:
        """DbC: an absent row is a vacancy only when the log never accepted an epoch.

        Reads and mutations call this while holding the same transaction that read
        the row, so a partial restore cannot mint token 1 over an old epoch. It
        writes nothing: the fail-closed path leaves the decision log untouched.
        """
        last_accepted = self._accepted_history(key)
        if last_accepted is not None:
            raise ClaimStateIntegrityError("CORRUPT_OR_MISSING_ROW", key, last_accepted)

    def read(self, repo: str, issue: int, *, kind: str = "issue") -> ClaimRow | None:
        repo_key, kind_key, issue_num = self._key(repo, issue, kind)
        key = (repo_key, kind_key, issue_num)
        with self._lock:
            # One snapshot: a concurrent first mint cannot land between the row and
            # the history read and make a lost row look like a vacancy (#5601).
            already_in_transaction = self._db.in_transaction
            try:
                self._db.execute("BEGIN")
                row = self._execute(
                    "SELECT repo, kind, issue, agent, session, state, expires_at, updated_at, token "
                    "FROM issue_claims WHERE repo = ? AND kind = ? AND issue = ?",
                    key,
                ).fetchone()
                if row is None:
                    self._refuse_missing_row_with_history(key)
            finally:
                if not already_in_transaction and self._db.in_transaction:
                    self._db.execute("ROLLBACK")
        if row is None or str(row["state"]) == ClaimState.UNHELD:
            return None
        return ClaimRow(
            repo=str(row["repo"]),
            issue=int(row["issue"]),
            agent=str(row["agent"]),
            session=str(row["session"]),
            state=ClaimState(str(row["state"])),
            expires_at=self._row_expires_at(row),
            token=validate_lease_token(row["token"]),
            kind=str(row["kind"]),
        )

    @staticmethod
    def _row_expires_at(row: sqlite3.Row) -> float | None:
        """An unreadable deadline is unknown, never evidence that a rival may take over."""
        raw = row["expires_at"]
        if raw is not None:
            return portable_lease_seconds(raw)
        # Only legacy NULL expiries may be reconstructed from the last heartbeat.
        updated = portable_lease_seconds(row["updated_at"])
        if updated is None:
            return None
        try:
            return _reservation_deadline(updated, cas_reserve_ttl_seconds(), explicit=False)
        except ValueError:
            return None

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
        expected_token: int | None = None,
    ) -> AcquireResult:
        """Atomically mint or renew the lease on ``(repo, kind, issue)`` for one agent+session.

        A fresh key mints epoch 1; a live lease renews idempotently for its own
        agent+session; a released or expired generation is reclaimed only by
        minting ``token + 1``; a live lease of anyone else is refused unchanged.
        With expected_token, only the named holder's still-open epoch can be
        renewed or reclaimed after expiry. Check under the same writer lock.
        Every outcome appends one claim-log entry (#5278). Raises ``ValueError``
        before any write unless *issue* is a positive ``int``, *kind* is valid and
        an explicit TTL produces a future deadline representable in UTC.
        """
        repo_key, kind_key, issue_num = self._key(repo, issue, kind)
        key = (repo_key, kind_key, issue_num)
        caller = (agent, session)
        if expected_token is not None:
            validate_lease_token(expected_token)
        explicit_ttl = reserve_ttl_s is not None
        if explicit_ttl:
            if isinstance(reserve_ttl_s, bool) or not isinstance(reserve_ttl_s, (int, float)):
                raise ValueError(f"reserve_ttl_s must be a finite number > 0, got {reserve_ttl_s!r}")
            try:
                ttl = float(reserve_ttl_s)
            except OverflowError as exc:
                raise ValueError("reserve_ttl_s exceeds the supported numeric range") from exc
        else:
            ttl = cas_reserve_ttl_seconds()
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError(f"reserve_ttl_s must be a finite number > 0, got {reserve_ttl_s!r}")

        with self._lock:

            def _mutate() -> AcquireResult:
                with self._write_transaction():
                    # A lock wait or busy retry can outlive the previous epoch.
                    now = time.time()
                    expires = _reservation_deadline(now, ttl, explicit=explicit_ttl)
                    row = self._db.execute(
                        "SELECT agent, session, state, expires_at, updated_at, token FROM issue_claims "
                        "WHERE repo = ? AND kind = ? AND issue = ?",
                        (repo_key, kind_key, issue_num),
                    ).fetchone()
                    if row is None:
                        # Before any decision is logged: a lost row with accepted
                        # history is corruption, not a fresh key (#5601).
                        self._refuse_missing_row_with_history(key)
                    token = validate_lease_token(row["token"]) if row is not None else 0
                    if expected_token is not None and (
                        row is None
                        or row["state"] != ClaimState.HELD
                        or token != expected_token
                        or (row["agent"], row["session"]) != caller
                    ):
                        self._log(key, "stale_token", "rejected", caller, token, reason=f"sent {expected_token}")
                        return AcquireResult(acquired=False)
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
                        return AcquireResult(acquired=True, token=1)
                    state = ClaimState(str(row["state"]))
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
                        return AcquireResult(acquired=True, token=token + 1)
                    holder_expires = self._row_expires_at(row)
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
                        return AcquireResult(acquired=True, renewed=True, token=token)
                    if not is_expired(holder_expires, now=now):
                        self._log(key, "held", "rejected", caller, token, prev, "live lease")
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
                            holder_expires_at=self._row_expires_at(fresh),
                        )
                    self._log(key, "reclaimed", "accepted", caller, token + 1, prev, "expired", token)
                    return AcquireResult(acquired=True, token=token + 1)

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
                with self._write_transaction():
                    row = self._db.execute(
                        "SELECT agent, session, state, token FROM issue_claims "
                        "WHERE repo = ? AND kind = ? AND issue = ?",
                        (repo_key, kind_key, issue_num),
                    ).fetchone()
                    if row is None:
                        self._refuse_missing_row_with_history(key)
                        self._log(key, "absent", "rejected", caller, 0, reason="no claim row for this key")
                        return False
                    row_token = validate_lease_token(row["token"])
                    row_agent, row_session = str(row["agent"]), str(row["session"])
                    prev = (row_agent, row_session)
                    if row_agent != agent or row_session != session:
                        self._log(key, "foreign_holder", "rejected", caller, row_token, prev, "not the holder")
                        return False
                    if expected_token is not None and row_token != expected_token:
                        self._log(key, "stale_token", "rejected", caller, row_token, prev, f"sent {expected_token}")
                        return False
                    if not is_legal_transition(ClaimState(row["state"]), ClaimState.UNHELD):
                        self._log(key, "already_released", "rejected", caller, row_token, prev, "epoch already closed")
                        return False
                    self._db.execute(
                        "UPDATE issue_claims SET state = ?, updated_at = ? WHERE repo = ? AND kind = ? AND issue = ?",
                        (ClaimState.UNHELD, now, repo_key, kind_key, issue_num),
                    )
                    self._log(key, "released", "accepted", caller, row_token, prev, predecessor=row_token)
                    return True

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
                with self._write_transaction():
                    row = self._db.execute(
                        "SELECT agent, session, state, token FROM issue_claims "
                        "WHERE repo = ? AND kind = ? AND issue = ?",
                        (repo_key, kind_key, issue_num),
                    ).fetchone()
                    row_token = validate_lease_token(row["token"]) if row is not None else 0
                    if row is None or str(row["state"]) == ClaimState.UNHELD:
                        self._log(
                            key,
                            "force_released",
                            "rejected",
                            caller,
                            row_token,
                            reason="no live epoch to force",
                        )
                        return None
                    row_agent, row_session = str(row["agent"]), str(row["session"])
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
                    return row_token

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
            # BEGIN may be interrupted after SQLite opens the snapshot. A refused
            # nested BEGIN must still leave the caller's transaction intact.
            already_in_transaction = self._db.in_transaction
            try:
                self._db.execute("BEGIN")
                entries, capped = self._claim_log_scan(key, page=page)
                # read() intentionally hides released rows. They still carry the epoch
                # that the next acquisition must advance.
                row = self._execute(
                    "SELECT token, state FROM issue_claims WHERE repo = ? AND kind = ? AND issue = ?", key
                ).fetchone()
            finally:
                if not already_in_transaction and self._db.in_transaction:
                    self._db.execute("ROLLBACK")
        return _audit_claim_epochs(entries, row, capped=capped)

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
    # Older rows may outlive the UTC calendar. Preserve the refusal and omit only the time.
    deadline = _utc_deadline(result.holder_expires_at)
    return {
        "available": True,
        "held": True,
        "agent": result.holder_agent,
        "session": result.holder_session,
        "reason": f"durable claim held by {result.holder_agent or 'another agent'}",
        "expires_at": deadline.isoformat() if deadline is not None else None,
    }
