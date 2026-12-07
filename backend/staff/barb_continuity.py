"""Multi-Barb persona continuity, scoped sub-role checkout, turnover ledger,
active task inventory, and CLI <-> Desktop App task routing & handoff protocol.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from staff.barb_lease_fence import BarbLeaseFenceMixin
from staff.barb_task_inventory import (  # noqa: F401 - re-exported for existing importers
    HANDOFF_STATES,
    TASK_SURFACES,
    BarbTaskInventoryMixin,
    _now_iso,
    classify_task_surface,
)
from staff.redaction import redact_sensitive_content, redact_value

BARB_SCOPES: tuple[str, ...] = tuple(
    (
        "barb:front-door barb:ci-shepherd barb:pr-queue barb:dispatch-coordinator barb:issue-triage barb:night-watch"
    ).split()
)
BARB_PERSONAS: tuple[str, ...] = tuple("grok-barb codex-barb claude-barb agy-barb cursor-barb rd-barb".split())
DEFAULT_LEASE_TTL_SECONDS = 14400
MAX_LEASE_TTL_SECONDS = 86400
AUTO_EXTEND_REMAINING_SEC = 3600


_SCHEMA = """
CREATE TABLE IF NOT EXISTS barb_scoped_leases (
    scope TEXT PRIMARY KEY, holder TEXT NOT NULL, persona TEXT NOT NULL DEFAULT '',
    machine TEXT NOT NULL DEFAULT '', epoch INTEGER NOT NULL DEFAULT 1,
    acquired_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '', last_turnover_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS barb_turnover_log (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, author TEXT NOT NULL,
    persona TEXT NOT NULL DEFAULT '', machine TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, summary TEXT NOT NULL,
    completed_json TEXT NOT NULL DEFAULT '[]', in_progress_json TEXT NOT NULL DEFAULT '[]',
    blockers_json TEXT NOT NULL DEFAULT '[]', next_actions_json TEXT NOT NULL DEFAULT '[]',
    lease_epoch INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_barb_turnover_created ON barb_turnover_log(created_at DESC);
CREATE TABLE IF NOT EXISTS barb_task_inventory (
    task_id TEXT PRIMARY KEY, title TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'barb:front-door',
    status TEXT NOT NULL DEFAULT 'pending', owner_persona TEXT NOT NULL DEFAULT '',
    machine TEXT NOT NULL DEFAULT '', repo TEXT NOT NULL DEFAULT '',
    issue_or_pr TEXT NOT NULL DEFAULT '', priority TEXT NOT NULL DEFAULT 'P1',
    surface TEXT NOT NULL DEFAULT 'headless_cli', handoff_state TEXT NOT NULL DEFAULT 'none',
    fencing_epoch INTEGER NOT NULL DEFAULT 1, handoff_request TEXT NOT NULL DEFAULT '',
    handoff_resolution TEXT NOT NULL DEFAULT '', artifact_ref TEXT NOT NULL DEFAULT '',
    next_action TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_barb_tasks_status ON barb_task_inventory(status, priority);
"""


def normalize_scope(scope: str) -> str:
    """Return the canonical (stripped) scope; ``ValueError`` unless known, ``barb:<subrole>``, or ``persona:<role>``."""
    norm = scope.strip()
    if (
        norm not in BARB_SCOPES
        and not (norm.startswith("barb:") and len(norm) > len("barb:"))
        and not (norm.startswith("persona:") and len(norm) > len("persona:"))
    ):
        raise ValueError(
            f"Invalid Barb scope '{scope}'. Expected one of {BARB_SCOPES}, 'barb:<subrole>', or 'persona:<role>'."
        )
    return norm


def _is_released(row: sqlite3.Row) -> bool:
    return bool(str(row["released_at"] or "").strip())


def clamp_lease_ttl_seconds(ttl_seconds: int) -> int:
    """Clamp requested lease TTL to the store's supported range."""
    return max(60, min(int(ttl_seconds), MAX_LEASE_TTL_SECONDS))


def _lease_expires_at(dt: datetime, ttl_seconds: int) -> str:
    exp_dt = datetime.fromtimestamp(dt.timestamp() + clamp_lease_ttl_seconds(ttl_seconds), tz=UTC)
    return _now_iso(exp_dt)


class BarbContinuityStore(BarbLeaseFenceMixin, BarbTaskInventoryMixin):
    """Thread-safe SQLite store for Multi-Barb leases, turnover log, and task inventory."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()  # re-entrant: a fenced write may call store methods
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)
            # Additive migration (#2911): release keeps the row so the epoch stays monotonic per scope.
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(barb_scoped_leases)")}
            if "released_at" not in cols:
                self._conn.execute("ALTER TABLE barb_scoped_leases ADD COLUMN released_at TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        """Release the sqlite handle.

        Callers that build a store inside a temp directory must be able to
        delete it: POSIX unlinks open files, Windows raises WinError 32 (#4977).
        """
        self._conn.close()

    def checkout_lease(
        self,
        *,
        scope: str,
        holder: str,
        persona: str = "",
        machine: str = "",
        summary: str = "",
        ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        force: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Acquire or renew a scoped Barb sub-role lease with monotonic epoch."""
        norm_scope = normalize_scope(scope)
        if not holder.strip():
            raise ValueError("holder must not be empty")
        dt = now if now is not None else datetime.now(UTC)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        now_s = _now_iso(dt)
        exp_s = _lease_expires_at(dt, ttl_seconds)
        with self._lock, self._conn:
            cur = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (norm_scope,)).fetchone()
            if cur is not None:
                is_expired = _is_released(cur) or str(cur["expires_at"]) <= now_s
                same_holder = str(cur["holder"]) == holder
                if not is_expired and not same_holder and not force:
                    return {"acquired": False, "conflict": True, "lease": self._row_to_lease(cur, now_s)}
                next_epoch = int(cur["epoch"]) + (0 if same_holder and not is_expired else 1)
                acquired_at = str(cur["acquired_at"]) if (same_holder and not is_expired) else now_s
                # Same live holder renews; an explicit takeover inherits the previous seat's
                # last turnover so the new seat sees its next_actions (seat continuity).
                keep_turnover = (same_holder and not is_expired) or force
                last_to = str(cur["last_turnover_id"]) if keep_turnover else ""
                self._conn.execute(
                    "UPDATE barb_scoped_leases SET holder=?, persona=?, machine=?, epoch=?, "
                    "acquired_at=?, heartbeat_at=?, expires_at=?, summary=?, last_turnover_id=?, released_at='' "
                    "WHERE scope=?",
                    (holder, persona, machine, next_epoch, acquired_at, now_s, exp_s, summary, last_to, norm_scope),
                )
            else:
                self._conn.execute(
                    "INSERT INTO barb_scoped_leases (scope, holder, persona, machine, epoch, "
                    "acquired_at, heartbeat_at, expires_at, summary, last_turnover_id) "
                    "VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, '')",
                    (norm_scope, holder, persona, machine, now_s, now_s, exp_s, summary),
                )
            row = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (norm_scope,)).fetchone()
        return {"acquired": True, "conflict": False, "lease": self._row_to_lease(row, now_s)}

    def heartbeat_lease(
        self,
        *,
        scope: str,
        holder: str,
        epoch: int,
        ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Extend a live lease owned by ``holder`` at ``epoch`` (no epoch bump)."""
        scope = normalize_scope(scope)
        dt = now if now is not None else datetime.now(UTC)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        now_s = _now_iso(dt)
        exp_s = _lease_expires_at(dt, ttl_seconds)
        with self._lock, self._conn:
            cur = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (scope,)).fetchone()
            if cur is None or _is_released(cur):
                return {"renewed": False, "reason": "not_found"}
            if str(cur["holder"]) != holder:
                return {"renewed": False, "reason": "holder_mismatch", "lease": self._row_to_lease(cur, now_s)}
            if str(cur["expires_at"]) <= now_s:
                return {"renewed": False, "reason": "expired", "lease": self._row_to_lease(cur, now_s)}
            if int(cur["epoch"]) != epoch:
                return {"renewed": False, "reason": "stale_epoch", "lease": self._row_to_lease(cur, now_s)}
            self._conn.execute(
                "UPDATE barb_scoped_leases SET heartbeat_at=?, expires_at=? WHERE scope=?", (now_s, exp_s, scope)
            )
            row = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (scope,)).fetchone()
        return {"renewed": True, "lease": self._row_to_lease(row, now_s)}

    def renew_lease(
        self,
        *,
        scope: str,
        caller_id: str,
        holder: str,
        persona: str = "",
        machine: str = "",
        summary: str | None = None,
        ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Renew a live lease, or re-acquire when expired or vacant (no epoch required)."""
        from staff.barb_lease_fence import _holder_bound_to  # noqa: PLC0415

        norm_scope = normalize_scope(scope)
        if not holder.strip():
            raise ValueError("holder must not be empty")
        dt = now if now is not None else datetime.now(UTC)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        now_s = _now_iso(dt)
        exp_s = _lease_expires_at(dt, ttl_seconds)
        with self._lock, self._conn:
            cur = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (norm_scope,)).fetchone()
            if cur is not None and not _is_released(cur) and str(cur["expires_at"]) > now_s:
                seat_holder = str(cur["holder"])
                if not _holder_bound_to(caller_id, seat_holder):
                    return {
                        "renewed": False,
                        "reacquired": False,
                        "conflict": True,
                        "reason": "held_by_other",
                        "lease": self._row_to_lease(cur, now_s),
                    }
                bump_epoch = seat_holder != holder
                next_epoch = int(cur["epoch"]) + (1 if bump_epoch else 0)
                row_persona = persona if persona else str(cur["persona"])
                row_machine = machine if machine else str(cur["machine"])
                row_summary = summary if summary is not None else str(cur["summary"])
                self._conn.execute(
                    "UPDATE barb_scoped_leases SET holder=?, persona=?, machine=?, epoch=?, "
                    "heartbeat_at=?, expires_at=?, summary=?, released_at='' WHERE scope=?",
                    (holder, row_persona, row_machine, next_epoch, now_s, exp_s, row_summary, norm_scope),
                )
                row = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (norm_scope,)).fetchone()
                return {"renewed": True, "reacquired": False, "lease": self._row_to_lease(row, now_s)}
            same_principal = cur is not None and _holder_bound_to(caller_id, str(cur["holder"]))
            last_to = str(cur["last_turnover_id"]) if same_principal and cur is not None else ""
            next_epoch = int(cur["epoch"]) + 1 if cur is not None else 1
            acquired_at = str(cur["acquired_at"]) if same_principal and cur is not None else now_s
            row_persona = persona or (str(cur["persona"]) if cur is not None else "")
            row_machine = machine or (str(cur["machine"]) if cur is not None else "")
            row_summary = summary if summary is not None else (str(cur["summary"]) if cur is not None else "")
            if cur is not None:
                self._conn.execute(
                    "UPDATE barb_scoped_leases SET holder=?, persona=?, machine=?, epoch=?, "
                    "acquired_at=?, heartbeat_at=?, expires_at=?, summary=?, last_turnover_id=?, released_at='' "
                    "WHERE scope=?",
                    (
                        holder,
                        row_persona,
                        row_machine,
                        next_epoch,
                        acquired_at,
                        now_s,
                        exp_s,
                        row_summary,
                        last_to,
                        norm_scope,
                    ),
                )
            else:
                self._conn.execute(
                    "INSERT INTO barb_scoped_leases (scope, holder, persona, machine, epoch, "
                    "acquired_at, heartbeat_at, expires_at, summary, last_turnover_id) "
                    "VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, '')",
                    (norm_scope, holder, row_persona, row_machine, now_s, now_s, exp_s, row_summary),
                )
            row = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (norm_scope,)).fetchone()
        return {"renewed": True, "reacquired": True, "lease": self._row_to_lease(row, now_s)}

    def handoff_lease(
        self,
        *,
        scope: str,
        author: str,
        persona: str,
        machine: str,
        summary: str,
        completed: list[str] | None = None,
        in_progress: list[str] | None = None,
        next_actions: list[str] | None = None,
        blockers: list[str] | None = None,
        takeover: bool = False,
        next_holder: str | None = None,
        next_persona: str = "",
        next_machine: str = "",
        ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomic turnover log plus release, direct transfer, or contested takeover."""
        norm_scope = normalize_scope(scope)
        dt = now if now is not None else datetime.now(UTC)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        now_s = _now_iso(dt)
        exp_s = _lease_expires_at(dt, ttl_seconds)
        handoff_summary = summary if summary.startswith("BARB-HANDOFF") else f"BARB-HANDOFF: {summary.strip()}"
        displaced_holder = ""
        with self._lock, self._conn:
            cur = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (norm_scope,)).fetchone()
            if not takeover:
                if cur is None or _is_released(cur) or str(cur["expires_at"]) <= now_s:
                    lease = self._row_to_lease(cur, now_s) if cur is not None else None
                    return {"handoff": False, "reason": "no_live_lease", "lease": lease}
                seat_holder = str(cur["holder"])
                if seat_holder != author:
                    return {
                        "handoff": False,
                        "reason": "holder_mismatch",
                        "lease": self._row_to_lease(cur, now_s),
                    }
                entry_id = self._insert_turnover(
                    cur,
                    scope=norm_scope,
                    author=author,
                    summary=handoff_summary,
                    persona=persona,
                    machine=machine,
                    completed=completed,
                    in_progress=in_progress,
                    blockers=blockers,
                    next_actions=next_actions,
                    now_s=now_s,
                )
                if next_holder:
                    dest_persona = next_persona or persona
                    dest_machine = next_machine.strip()
                    next_epoch = int(cur["epoch"]) + 1
                    self._conn.execute(
                        "UPDATE barb_scoped_leases SET holder=?, persona=?, machine=?, epoch=?, "
                        "acquired_at=?, heartbeat_at=?, expires_at=?, last_turnover_id=?, released_at='' "
                        "WHERE scope=?",
                        (
                            next_holder,
                            dest_persona,
                            dest_machine,
                            next_epoch,
                            now_s,
                            now_s,
                            exp_s,
                            entry_id,
                            norm_scope,
                        ),
                    )
                    mode = "push_transfer"
                else:
                    self._conn.execute(
                        "UPDATE barb_scoped_leases SET holder='', released_at=?, expires_at=? WHERE scope=?",
                        (now_s, now_s, norm_scope),
                    )
                    mode = "push_release"
            else:
                if (
                    cur is not None
                    and not _is_released(cur)
                    and str(cur["expires_at"]) > now_s
                    and str(cur["holder"]).strip()
                ):
                    displaced_holder = str(cur["holder"])
                entry_id = self._insert_turnover(
                    cur,
                    scope=norm_scope,
                    author=author,
                    summary=handoff_summary,
                    persona=persona,
                    machine=machine,
                    completed=completed,
                    in_progress=in_progress,
                    blockers=blockers,
                    next_actions=next_actions,
                    now_s=now_s,
                )
                prev_turnover = str(cur["last_turnover_id"]) if cur is not None else ""
                last_to = prev_turnover if prev_turnover.strip() else entry_id
                if cur is not None:
                    next_epoch = int(cur["epoch"]) + 1
                    self._conn.execute(
                        "UPDATE barb_scoped_leases SET holder=?, persona=?, machine=?, epoch=?, "
                        "acquired_at=?, heartbeat_at=?, expires_at=?, summary=?, last_turnover_id=?, released_at='' "
                        "WHERE scope=?",
                        (author, persona, machine, next_epoch, now_s, now_s, exp_s, summary, last_to, norm_scope),
                    )
                else:
                    self._conn.execute(
                        "INSERT INTO barb_scoped_leases (scope, holder, persona, machine, epoch, "
                        "acquired_at, heartbeat_at, expires_at, summary, last_turnover_id) "
                        "VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
                        (norm_scope, author, persona, machine, now_s, now_s, exp_s, summary, entry_id),
                    )
                mode = "pull_takeover"
            row = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (norm_scope,)).fetchone()
            turnover_row = self._conn.execute("SELECT * FROM barb_turnover_log WHERE id = ?", (entry_id,)).fetchone()
        out: dict[str, Any] = {
            "handoff": True,
            "mode": mode,
            "turnover_id": entry_id,
            "turnover": self._row_to_turnover(turnover_row),
            "lease": self._row_to_lease(row, now_s),
        }
        if displaced_holder:
            out["displaced_holder"] = displaced_holder
        return out

    def release_lease(
        self,
        *,
        scope: str,
        holder: str,
        require_turnover: bool = True,
        turnover: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Release a scoped Barb lease, enforcing shift-end turnover compliance.

        ``turnover`` (``append_turnover`` keywords other than scope/author/now) is written only after the
        holder is validated, in the same transaction as the release. The row is kept (holder cleared,
        ``released_at`` set) so the scope's epoch stays monotonic across release and re-checkout.
        """
        scope = normalize_scope(scope)
        now_s = _now_iso(now)
        with self._lock, self._conn:
            cur = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (scope,)).fetchone()
            if cur is None or _is_released(cur):
                return {"released": False, "reason": "not_found", "turnover_compliant": True}
            if str(cur["holder"]) != holder:
                return {"released": False, "reason": "holder_mismatch", "lease": self._row_to_lease(cur, now_s)}
            if turnover is not None:
                self._insert_turnover(cur, scope=scope, author=holder, now_s=now_s, **turnover)
            has_turnover = turnover is not None or bool(str(cur["last_turnover_id"]).strip())
            if require_turnover and not has_turnover:
                return {
                    "released": False,
                    "reason": "turnover_required_before_release",
                    "turnover_compliant": False,
                    "lease": self._row_to_lease(cur, now_s),
                }
            # expires_at=now as well, so a pre-#2911 build (no released_at) also sees the seat as vacant.
            self._conn.execute(
                "UPDATE barb_scoped_leases SET holder='', released_at=?, expires_at=? WHERE scope=?",
                (now_s, now_s, scope),
            )
        return {"released": True, "turnover_compliant": has_turnover, "scope": scope, "holder": holder}

    def list_leases(self, *, include_expired: bool = False, now: datetime | None = None) -> list[dict[str, Any]]:
        now_s = _now_iso(now)
        with self._lock:
            rows = self._conn.execute("SELECT * FROM barb_scoped_leases ORDER BY scope ASC").fetchall()
        leases = [self._row_to_lease(r, now_s) for r in rows]
        return leases if include_expired else [x for x in leases if x["active"]]

    @staticmethod
    def _row_to_lease(row: sqlite3.Row, now_s: str) -> dict[str, Any]:
        d: dict[str, Any] = {k: (int(row[k]) if k == "epoch" else str(row[k] or "")) for k in row.keys()}
        d["active"] = str(d["expires_at"]) > now_s and not d.get("released_at")
        d["turnover_compliant"] = bool(d["last_turnover_id"])
        return d

    def append_turnover(
        self,
        *,
        scope: str,
        author: str,
        summary: str,
        persona: str = "",
        machine: str = "",
        completed: list[str] | None = None,
        in_progress: list[str] | None = None,
        blockers: list[str] | None = None,
        next_actions: list[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Append a shift turnover entry and mark any matching active lease compliant."""
        now_s = _now_iso(now)
        with self._lock, self._conn:
            cur = self._conn.execute("SELECT * FROM barb_scoped_leases WHERE scope = ?", (scope,)).fetchone()
            entry_id = self._insert_turnover(
                cur,
                scope=scope,
                author=author,
                summary=summary,
                persona=persona,
                machine=machine,
                completed=completed,
                in_progress=in_progress,
                blockers=blockers,
                next_actions=next_actions,
                now_s=now_s,
            )
            row = self._conn.execute("SELECT * FROM barb_turnover_log WHERE id = ?", (entry_id,)).fetchone()
        return self._row_to_turnover(row)

    def _insert_turnover(
        self,
        cur: sqlite3.Row | None,
        *,
        scope: str,
        author: str,
        summary: str,
        now_s: str,
        persona: str = "",
        machine: str = "",
        completed: list[str] | None = None,
        in_progress: list[str] | None = None,
        blockers: list[str] | None = None,
        next_actions: list[str] | None = None,
    ) -> str:
        """Insert a turnover row in the caller's transaction (lock held) and return its id.

        The turnover ledger is a shared surface (#3095): every free-text field
        runs through the same deny-by-default gate as conversation threads
        (``staff.redaction``, which also resolves private-role classification
        spans -- ``staff.private_surface_gate``) before it is persisted.
        """
        if not summary.strip():
            raise ValueError("Turnover summary must not be empty")
        entry_id = f"to-{uuid.uuid4().hex[:10]}"
        live = cur if cur is not None and not _is_released(cur) else None
        self._conn.execute(
            "INSERT INTO barb_turnover_log (id, scope, author, persona, machine, created_at, summary, "
            "completed_json, in_progress_json, blockers_json, next_actions_json, lease_epoch) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entry_id,
                scope,
                author,
                persona,
                machine,
                now_s,
                redact_sensitive_content(summary.strip()),
                json.dumps(redact_value(completed or [])),
                json.dumps(redact_value(in_progress or [])),
                json.dumps(redact_value(blockers or [])),
                json.dumps(redact_value(next_actions or [])),
                int(live["epoch"]) if live is not None else 0,
            ),
        )
        if live is not None and str(live["holder"]) == author:
            self._conn.execute(
                "UPDATE barb_scoped_leases SET last_turnover_id = ?, heartbeat_at = ? WHERE scope = ?",
                (entry_id, now_s, scope),
            )
        return entry_id

    def list_turnover(self, *, scope: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        cap = max(1, min(limit, 200))
        with self._lock:
            if scope:
                rows = self._conn.execute(
                    "SELECT * FROM barb_turnover_log WHERE scope = ? ORDER BY created_at DESC LIMIT ?", (scope, cap)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM barb_turnover_log ORDER BY created_at DESC LIMIT ?", (cap,)
                ).fetchall()
        return [self._row_to_turnover(r) for r in rows]

    @staticmethod
    def _row_to_turnover(row: sqlite3.Row) -> dict[str, Any]:
        d: dict[str, Any] = {
            k: str(row[k] or "") for k in ("id", "scope", "author", "persona", "machine", "created_at", "summary")
        }
        d.update(
            {k: json.loads(row[f"{k}_json"] or "[]") for k in ("completed", "in_progress", "blockers", "next_actions")}
        )
        d["lease_epoch"] = int(row["lease_epoch"])
        return d

    def continuity_snapshot(self, *, turnover_limit: int = 15, now: datetime | None = None) -> dict[str, Any]:
        """Return full multi-Barb continuity snapshot for seamless agent takeover."""
        leases = self.list_leases(include_expired=True, now=now)
        turnovers, tasks = self.list_turnover(limit=turnover_limit), self.list_tasks(limit=100)
        active = [x for x in leases if x["active"]]
        return {
            "supported_scopes": list(BARB_SCOPES),
            "supported_personas": list(BARB_PERSONAS),
            "active_leases": active,
            "all_leases": leases,
            "turnover_compliance": {
                "active_scopes": len(active),
                "compliant_scopes": sum(1 for x in active if x["turnover_compliant"]),
                "pending_turnover_scopes": [x["scope"] for x in active if not x["turnover_compliant"]],
                "total_turnover_entries": len(turnovers),
            },
            "recent_turnover": turnovers,
            "active_tasks": [t for t in tasks if t["status"] != "completed"],
            "needs_desktop_handoffs": [t for t in tasks if t["handoff_state"] == "needs_desktop"],
            "resume_ready_handoffs": [t for t in tasks if t["handoff_state"] == "resume_ready"],
        }


_DEFAULT_STORE: BarbContinuityStore | None = None
_DEFAULT_LOCK = threading.Lock()


def get_barb_continuity_store(db_path: Path | None = None) -> BarbContinuityStore:
    """Return process-wide BarbContinuityStore singleton (or custom db_path instance)."""
    global _DEFAULT_STORE
    if db_path is not None:
        return BarbContinuityStore(db_path)
    with _DEFAULT_LOCK:
        if _DEFAULT_STORE is None:
            env_path = os.environ.get("BARB_CONTINUITY_DB", "").strip()
            default_p = (
                Path(env_path)
                if env_path
                else Path(__file__).resolve().parents[2] / "state" / "barb_continuity.sqlite3"
            )
            _DEFAULT_STORE = BarbContinuityStore(default_p)
        return _DEFAULT_STORE
