"""Shared lease table for lane claims (Panel th_70cbb5fe6df8, issue #5278).

One SQLite table replaces per-host lease files. ``claim`` is atomic
(BEGIN IMMEDIATE): the first live holder wins, an expired lease can be
reclaimed by anyone, and only the current holder can release. Expiry is
evaluated against the caller-supplied ``now`` so tests (and hosts with
skewed clocks) get deterministic behavior.
"""

from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path


class SharedLeaseTable:
    """Atomic per-PR lane leases backed by a single SQLite table."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lane_leases (
                    pr_key TEXT PRIMARY KEY,
                    holder TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @staticmethod
    def _resolve_now(now: float | None) -> float:
        return time.time() if now is None else float(now)

    @staticmethod
    def _resolve_ttl(ttl_seconds: float) -> float:
        """Post: a finite, strictly positive lease length, else ``ValueError``.

        A non-positive or non-finite TTL would write a row that is already stale,
        so ``claim`` would report a win while ``holder`` reads ``None`` -- the
        caller would believe it owns the lane and write into a dead lease.
        """
        if isinstance(ttl_seconds, bool):
            raise ValueError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}") from exc
        if not math.isfinite(ttl) or ttl <= 0.0:
            raise ValueError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")
        return ttl

    def claim(self, pr_key: str, holder: str, ttl_seconds: float, now: float | None = None) -> bool:
        """Take the lease if free or expired; return True when this holder won.

        Pre: ``ttl_seconds`` is a finite number greater than zero. The check runs
        before the connection opens, so a refused claim writes no row.
        """
        ttl = self._resolve_ttl(ttl_seconds)
        moment = self._resolve_now(now)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT holder, expires_at FROM lane_leases WHERE pr_key = ?",
                (pr_key,),
            ).fetchone()
            if row is not None and row[1] > moment and row[0] != holder:
                conn.rollback()
                return False
            conn.execute(
                """
                INSERT INTO lane_leases (pr_key, holder, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(pr_key) DO UPDATE SET
                    holder = excluded.holder,
                    expires_at = excluded.expires_at
                """,
                (pr_key, holder, moment + ttl),
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def holder(self, pr_key: str, now: float | None = None) -> str | None:
        """Return the live holder for ``pr_key`` or None when free/expired."""
        moment = self._resolve_now(now)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT holder, expires_at FROM lane_leases WHERE pr_key = ?",
                (pr_key,),
            ).fetchone()
        finally:
            conn.close()
        if row is None or row[1] <= moment:
            return None
        return str(row[0])

    def release(self, pr_key: str, holder: str, now: float | None = None) -> bool:
        """Release only when ``holder`` is the current live holder."""
        moment = self._resolve_now(now)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT holder, expires_at FROM lane_leases WHERE pr_key = ?",
                (pr_key,),
            ).fetchone()
            if row is None or row[1] <= moment or row[0] != holder:
                conn.rollback()
                return False
            conn.execute("DELETE FROM lane_leases WHERE pr_key = ?", (pr_key,))
            conn.commit()
            return True
        finally:
            conn.close()
