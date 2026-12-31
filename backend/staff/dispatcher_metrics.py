"""Small, deterministic aggregation for dispatcher provenance and fallback metrics."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from staff.barb_lease_fence import BARB_ID_SUFFIXES, BARB_SEAT_IDS, is_barb_seat

MAX_FALLBACK_SECONDS = 2**53 - 1  # Largest safe integer for JSON clients, also fits SQLite.
MAX_FALLBACK_ROLE_LENGTH = 80


def validate_fallback_measurement(role: str | None, fallback_seconds: int | None) -> None:
    """A completed interval needs both a canonical persona and a whole duration, or neither."""
    if role is None and fallback_seconds is None:
        return
    from staff.persona_fallback_lease import validate_role_name  # noqa: PLC0415 — imports staff.store transitively

    if not isinstance(role, str) or len(role) > MAX_FALLBACK_ROLE_LENGTH or validate_role_name(role) != role:
        raise ValueError("fallback_seconds requires a canonical persona role")
    if type(fallback_seconds) is not int or not 0 <= fallback_seconds <= MAX_FALLBACK_SECONDS:
        raise ValueError("role requires non-negative whole fallback_seconds")


class DispatcherRateLimitError(RuntimeError):
    """The dispatcher fallback ledger exceeded its per-principal write rate."""


def dispatcher_origin(principal: str, principal_type: str = "") -> str:
    """Classify provenance from authenticated identity/type, never request fields."""
    from identity import identity_manager  # noqa: PLC0415 — avoid import cycle with staff.store

    normalized = principal.removeprefix("principal:")
    prin = identity_manager.get_principal(normalized)
    if prin is not None and is_barb_seat(prin):
        # Legacy bucket name ``grok``: all Barb lane principals share this metrics origin (#3064).
        return "grok"
    if normalized in BARB_SEAT_IDS or any(normalized.endswith(suffix) for suffix in BARB_ID_SUFFIXES):
        return "grok"
    if normalized == "scheduler":
        return "schedule"
    if normalized == "watch_tick":
        return "watch_tick"
    if principal_type == "human":
        return "console"
    return "other"


def record_dispatcher_fallback(
    database: str | Path,
    *,
    reason: str,
    task_class: str,
    est_grok_turns: int,
    created_at: str,
    principal: str,
    idempotency_key: str,
    rate_window_since: str,
    role: str | None = None,
    fallback_seconds: int | None = None,
) -> dict[str, Any]:
    """Persist a fallback once per key and enforce a 60 writes/minute principal cap."""
    validate_fallback_measurement(role, fallback_seconds)
    conn = sqlite3.connect(database, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            count = conn.execute(
                "SELECT count(*) FROM dispatcher_fallbacks WHERE principal = ? AND created_at >= ?",
                (principal, rate_window_since),
            ).fetchone()[0]
            if int(count) >= 60:
                raise DispatcherRateLimitError(principal)
            conn.execute(
                """INSERT OR IGNORE INTO dispatcher_fallbacks
                (idempotency_key, principal, reason, task_class, est_grok_turns, created_at, role, fallback_seconds)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (idempotency_key, principal, reason, task_class, est_grok_turns, created_at, role, fallback_seconds),
            )
            row = conn.execute(
                """SELECT reason, task_class, est_grok_turns, created_at, role, fallback_seconds
                FROM dispatcher_fallbacks WHERE principal = ? AND idempotency_key = ?""",
                (principal, idempotency_key),
            ).fetchone()
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return {key: row[key] for key in row.keys() if row[key] is not None}
    finally:
        conn.close()


def dispatcher_rows_since(database: str | Path, since: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read only the bounded columns needed to aggregate dispatcher metrics."""
    conn = sqlite3.connect(database, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        runs = conn.execute(
            """SELECT requested_by, dispatched_by, dispatch_origin, created_at, status, repo,
            verification, target_kind, target_ref, artifact, pr_number, role, outcome, machine, provider
            FROM runs WHERE created_at >= ? AND retry_of = ''""",
            (since,),
        ).fetchall()
        fallbacks = conn.execute(
            """SELECT reason, task_class, est_grok_turns, created_at, role, fallback_seconds
            FROM dispatcher_fallbacks WHERE created_at >= ?""",
            (since,),
        ).fetchall()
        return [dict(row) for row in runs], [dict(row) for row in fallbacks]
    finally:
        conn.close()


def aggregate_dispatcher_metrics(
    runs: list[dict[str, Any]],
    fallbacks: list[dict[str, Any]],
    *,
    days: int,
    today: date | None = None,
) -> dict[str, Any]:
    """Build daily measured counts and explicitly labelled turn estimates."""
    end = today or datetime.now(UTC).date()
    first = end - timedelta(days=days - 1)
    date_range = [first + timedelta(days=offset) for offset in range(days)]
    run_days: dict[str, list[dict[str, Any]]] = defaultdict(list)
    fallback_days: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for run in runs:
        run_days[str(run["created_at"])[:10]].append(run)
    for fallback in fallbacks:
        fallback_days[str(fallback["created_at"])[:10]].append(fallback)

    daily: list[dict[str, Any]] = []
    for day in date_range:
        key = day.isoformat()
        day_runs = run_days[key]
        day_fallbacks = fallback_days[key]
        grok_runs = sum(1 for run in day_runs if run.get("dispatch_origin") == "grok")
        fallback_count = len(day_fallbacks)
        denominator = grok_runs + fallback_count
        # A ``not_applicable`` verdict means there was nothing to verify (#3048), so it is
        # neither a false success nor part of the verified-success denominator.
        successes = [
            run for run in day_runs if run.get("status") == "succeeded" and run.get("verification") != "not_applicable"
        ]
        verified = sum(1 for run in successes if run.get("verification") == "verified")
        reason_counts = dict(Counter(str(row["reason"]) for row in day_fallbacks))
        seconds_by_role: Counter[str] = Counter()
        unmeasured = 0
        for row in day_fallbacks:
            if row.get("role") is None or row.get("fallback_seconds") is None:
                unmeasured += 1
            else:
                seconds_by_role[row["role"]] += row["fallback_seconds"]
        turns = sum(int(row["est_grok_turns"]) for row in day_fallbacks)
        issue_prs: dict[str, set[str]] = defaultdict(set)
        for run in day_runs:
            if run.get("target_kind") == "issue" and run.get("pr_number"):
                issue = f"{run.get('repo', '')}#{run.get('target_ref', '')}"
                issue_prs[issue].add(str(run["pr_number"]))
        duplicates = {issue: len(prs) - 1 for issue, prs in issue_prs.items() if len(prs) > 1}
        daily.append(
            {
                "date": key,
                "grok_dispatches": grok_runs,
                "grok_fallbacks": fallback_count,
                "dispatch_ratio": grok_runs / denominator if denominator else 0.0,
                "fallbacks_by_reason": reason_counts,
                "reported_fallback_hours_by_role": {role: seconds / 3600 for role, seconds in seconds_by_role.items()},
                "unmeasured_fallbacks": unmeasured,
                "verified_success_rate": verified / len(successes) if successes else 0.0,
                "false_success_count": sum(1 for run in successes if run.get("verification") != "verified"),
                "duplicate_prs_by_issue": duplicates,
                "estimated_grok_turns_avoided": {"value": turns, "estimate": True},
            }
        )
    return {"days": daily}
