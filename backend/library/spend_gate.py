"""Pre-call spend reservation gate for isolated paid-retrieval credits (#5159).

Billing exports lag real spend, so every paid call must first reserve its
estimated cost against the credit budget in a local SQLite ledger. Until a
billing-export check confirms the expected SKUs bill to the expected credit
with zero uncovered cost, only a bounded number of canary calls is allowed. A
bad export halts the gate permanently for that ledger.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from library.outbound_fence import OutboundItem, require_public_payload

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS spend_reservations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL,
        sku TEXT NOT NULL,
        estimate_cents INTEGER NOT NULL CHECK(estimate_cents > 0),
        actual_cents INTEGER CHECK(actual_cents IS NULL OR actual_cents >= 0),
        reserved_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS spend_gate_state (
        project_id TEXT PRIMARY KEY,
        billing_verified INTEGER NOT NULL DEFAULT 0,
        halted INTEGER NOT NULL DEFAULT 0
    )""",
)


class SpendRefused(PermissionError):
    """A paid call may not proceed under the credit policy."""


@dataclass(frozen=True)
class CreditPolicy:
    project_id: str
    credit_id: str
    allowed_skus: frozenset[str]
    budget_cents: int
    not_before: datetime
    canary_max_calls: int

    def __post_init__(self) -> None:
        if not self.project_id or not self.credit_id or not self.allowed_skus:
            raise ValueError("credit policy needs a project, a credit id and at least one sku")
        if self.budget_cents < 1 or self.canary_max_calls < 1:
            raise ValueError("budget and canary cap must be positive")
        if self.not_before.tzinfo is None:
            raise ValueError("not_before must be timezone-aware")


@dataclass(frozen=True)
class BillingRow:
    sku: str
    credit_id: str
    uncovered_cents: int


@dataclass(frozen=True)
class Reservation:
    id: int
    sku: str
    estimate_cents: int


class SpendGate:
    """Ledger-backed reservation gate for one isolated credit project."""

    def __init__(self, db_path: Path, policy: CreditPolicy) -> None:
        self._db = db_path
        self._policy = policy
        with closing(self._connect()) as conn, conn:
            for statement in _SCHEMA:
                conn.execute(statement)
            conn.execute("INSERT OR IGNORE INTO spend_gate_state(project_id) VALUES (?)", (policy.project_id,))

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db, isolation_level="IMMEDIATE")

    def _state(self, conn: sqlite3.Connection) -> tuple[bool, bool]:
        row = conn.execute(
            "SELECT billing_verified, halted FROM spend_gate_state WHERE project_id = ?", (self._policy.project_id,)
        ).fetchone()
        return bool(row[0]), bool(row[1])

    def _committed(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(COALESCE(actual_cents, estimate_cents)), 0) "
            "FROM spend_reservations WHERE project_id = ?",
            (self._policy.project_id,),
        ).fetchone()
        return int(row[0])

    def committed_cents(self) -> int:
        """Settled actuals plus open estimates for this project."""
        with closing(self._connect()) as conn:
            return self._committed(conn)

    def reserve(self, sku: str, estimate_cents: int, *, now: datetime) -> Reservation:
        """Record a reservation or raise ``SpendRefused``; never partially reserves."""
        if isinstance(estimate_cents, bool) or not isinstance(estimate_cents, int) or estimate_cents < 1:
            raise ValueError("estimate_cents must be a positive integer")
        policy = self._policy
        with closing(self._connect()) as conn, conn:
            verified, halted = self._state(conn)
            if halted:
                raise SpendRefused("spend gate is halted by a failed billing-export check")
            if now < policy.not_before:
                raise SpendRefused("paid calls are not allowed before the policy start time")
            if sku not in policy.allowed_skus:
                raise SpendRefused("sku is not allow-listed for this credit project")
            if self._committed(conn) + estimate_cents > policy.budget_cents:
                raise SpendRefused("reservation would exceed the credit budget")
            calls = conn.execute(
                "SELECT COUNT(*) FROM spend_reservations WHERE project_id = ?", (policy.project_id,)
            ).fetchone()[0]
            if not verified and calls >= policy.canary_max_calls:
                raise SpendRefused("canary call cap reached; verify the billing export before batch runs")
            cursor = conn.execute(
                "INSERT INTO spend_reservations(project_id, sku, estimate_cents, reserved_at) VALUES (?, ?, ?, ?)",
                (policy.project_id, sku, estimate_cents, now.isoformat()),
            )
            return Reservation(id=int(cursor.lastrowid or 0), sku=sku, estimate_cents=estimate_cents)

    def settle(self, reservation: Reservation, *, actual_cents: int) -> None:
        """Replace an open reservation's estimate with the billed amount, exactly once."""
        if isinstance(actual_cents, bool) or not isinstance(actual_cents, int) or actual_cents < 0:
            raise ValueError("actual_cents must be a non-negative integer")
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE spend_reservations SET actual_cents = ? "
                "WHERE id = ? AND project_id = ? AND actual_cents IS NULL",
                (actual_cents, reservation.id, self._policy.project_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("reservation is unknown or already settled")

    def verify_billing_export(self, rows: Sequence[BillingRow]) -> None:
        """Unlock batch runs iff every row bills an allowed SKU to the credit with no uncovered cost.

        Any mismatch halts the gate (fail closed) and raises ``SpendRefused``.
        """
        policy = self._policy
        ok = bool(rows) and all(
            row.sku in policy.allowed_skus and row.credit_id == policy.credit_id and row.uncovered_cents == 0
            for row in rows
        )
        column = "billing_verified" if ok else "halted"
        with closing(self._connect()) as conn, conn:
            conn.execute(f"UPDATE spend_gate_state SET {column} = 1 WHERE project_id = ?", (policy.project_id,))
        if not ok:
            raise SpendRefused("billing export failed verification; spend gate halted")


def authorize_outbound(
    gate: SpendGate,
    items: Sequence[OutboundItem],
    *,
    sku: str,
    estimate_cents: int,
    now: datetime,
) -> tuple[tuple[str, ...], Reservation]:
    """Apply the PUBLIC-only fence first, then reserve spend; the only paid-call entry point."""
    texts = require_public_payload(items)
    return texts, gate.reserve(sku, estimate_cents, now=now)
