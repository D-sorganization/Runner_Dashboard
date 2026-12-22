"""Hourly merge-count and PR cycle-time buckets cached in SQLite (#5218)."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from statistics import median
from typing import Any

from delivery_metrics.db import iso_utc, transaction
from time_utils import parse_github_ts

# Medians cannot be combined across repos, so the fleet-wide series has its own rows.
FLEET_KEY = "*"


def _hour_start(moment: datetime) -> str:
    return iso_utc(moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0))


def rebuild_hourly_buckets(conn: sqlite3.Connection) -> int:
    """Recompute every bucket from the stored merged pulls; return the row count.

    Post: ``dm_hourly`` holds one row per repo and hour with a merge, plus one
    ``FLEET_KEY`` row per hour. Repeating the call leaves the same rows.
    """
    cycles: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in conn.execute("SELECT repo_full, created_at, merged_at FROM dm_pulls WHERE merged_at IS NOT NULL"):
        created, merged = parse_github_ts(row["created_at"]), parse_github_ts(row["merged_at"])
        if created is None or merged is None:
            continue
        seconds = max(0.0, (merged - created).total_seconds())
        hour = _hour_start(merged)
        cycles[(row["repo_full"], hour)].append(seconds)
        cycles[(FLEET_KEY, hour)].append(seconds)
    with transaction(conn):
        conn.execute("DELETE FROM dm_hourly")
        conn.executemany(
            "INSERT INTO dm_hourly (repo_full, hour_start, merges, median_cycle_seconds) VALUES (?,?,?,?)",
            [(repo, hour, len(values), median(values)) for (repo, hour), values in cycles.items()],
        )
    return len(cycles)


def list_hourly_buckets(
    conn: sqlite3.Connection,
    *,
    since: datetime,
    until: datetime,
    repo_full: str | None = None,
) -> list[dict[str, Any]]:
    """Cached buckets overlapping ``[since, until]``, oldest first; hours without a merge are absent."""
    rows = conn.execute(
        """
        SELECT hour_start, merges, median_cycle_seconds FROM dm_hourly
        WHERE repo_full=? AND hour_start >= ? AND hour_start <= ?
        ORDER BY hour_start
        """,
        (repo_full or FLEET_KEY, _hour_start(since), _hour_start(until)),
    ).fetchall()
    return [
        {
            "hour_start": row["hour_start"],
            "merges": int(row["merges"]),
            "median_cycle_seconds": float(row["median_cycle_seconds"]),
        }
        for row in rows
    ]
