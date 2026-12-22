"""Per-provider usage rows for ``GET /api/usage`` (#5221).

One row per subscription provider: what the staff run ledger observed, plus the
plan limit and reset only when a source reported them. A missing limit, reset or
ledger is labelled ``Unknown``; nothing is estimated or defaulted.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from agent_remediation.provider_registry import canonical_provider_id

from staff import quota, usage, usage_snapshot

log = logging.getLogger("dashboard.staff.provider_usage")

UNKNOWN = "Unknown"
# Provider id → display label, in display order.
PROVIDERS: dict[str, str] = {
    "claude": "Claude Code",
    "codex": "Codex",
    "antigravity": "Antigravity / Gemini",
    "cursor-agent": "Cursor",
    "grok": "Grok",
    "qwen": "Qwen Code",
    "muse": "Muse Code",
}
_ROW_BY_CANONICAL = {canonical_provider_id(p): p for p in PROVIDERS} | {canonical_provider_id("gemini"): "antigravity"}
_COUNTERS = ("runs", "input_tokens", "output_tokens", "wall_seconds")


def _row_id(provider: str) -> str | None:
    """The row a provider spelling belongs to; None when it has no row."""
    try:
        return _ROW_BY_CANONICAL.get(canonical_provider_id(provider))
    except KeyError:
        return None


def _observed(ledger: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    totals: dict[str, dict[str, Any]] = {
        p: {"runs": 0, "input_tokens": 0, "output_tokens": 0, "wall_seconds": 0.0} for p in PROVIDERS
    }
    for entry in ledger:
        row_id = _row_id(entry["key"])
        if row_id is not None:
            for counter in _COUNTERS:
                totals[row_id][counter] += entry[counter]
    return totals


def _limit(used_percent: float | None, resets_at: str | None, source: str | None, label: str) -> dict[str, Any]:
    return {
        "used_percent": used_percent,
        "limit_label": label,
        "resets_at": resets_at,
        "reset_label": resets_at or UNKNOWN,
        "limit_source": source,
    }


def _plan_limit(snapshot: quota.QuotaSnapshot) -> dict[str, Any] | None:
    """Limit from this node's own plan reader; None when no window is open."""
    peak = snapshot.peak()
    if peak is None:
        return None
    window = peak.to_dict()
    return _limit(window["used_percent"], window["resets_at"], snapshot.source, f"100% of {peak.name} window")


def _relayed(used_percent: float | None, resets_at: str | None) -> dict[str, Any]:
    """A Usage-Tracker reading: the reset stays known even when the limit is not."""
    label = UNKNOWN if used_percent is None else "100% of plan quota"
    return _limit(used_percent, resets_at, "usage-tracker", label)


def _fleet_limits(fleet: Mapping[str, Any], now: datetime) -> dict[str, dict[str, Any]]:
    """Limits relayed by Usage-Tracker; stale or already-reset readings are dropped."""
    if fleet.get("snapshot_stale"):
        return {}
    limits: dict[str, dict[str, Any]] = {}
    for entry in fleet["providers"]:
        row_id, used, reset = _row_id(entry["provider"]), entry["quota_used_pct"], entry["reset_at"]
        if row_id is None or (used is None and reset is None):
            continue
        resets_at = datetime.fromisoformat(reset).astimezone(UTC) if reset else None
        if resets_at is not None and resets_at <= now:
            continue
        iso = resets_at.isoformat().replace("+00:00", "Z") if resets_at else None
        held = limits.get(row_id)
        # Two ids can share a row (agy, gemini): a known limit outranks a known reset
        # alone, the fuller plan wins between limits, and a surviving reset fills in
        # only where the winner has none.
        if held is None:
            limits[row_id] = _relayed(used, iso)
        elif used is not None and (held["used_percent"] is None or used > held["used_percent"]):
            limits[row_id] = _relayed(used, held["resets_at"] or iso)
        elif held["resets_at"] is None and iso is not None:
            held["resets_at"] = held["reset_label"] = iso
    return limits


def rows(
    *,
    ledger: Iterable[Mapping[str, Any]] | None,
    plans: Mapping[str, quota.QuotaSnapshot],
    fleet: Mapping[str, Any],
    now: datetime,
) -> list[dict[str, Any]]:
    """One row per :data:`PROVIDERS` entry.

    Pre: ``ledger`` is ``RunStore.usage_by("provider")`` or None when unreadable;
    ``fleet`` is ``usage_snapshot.view``; ``now`` is tz-aware.
    Post: ``observed`` is None only for an unreadable ledger; ``used_percent`` is
    None exactly when ``limit_label`` is ``Unknown``. This node's reader wins over
    Usage-Tracker.
    """
    observed = _observed(ledger) if ledger is not None else {}
    relayed = _fleet_limits(fleet, now)
    result = []
    for provider, label in PROVIDERS.items():
        plan = plans.get(provider)
        limit = (_plan_limit(plan) if plan else None) or relayed.get(provider) or _limit(None, None, None, UNKNOWN)
        result.append(
            {
                "provider": provider,
                "label": label,
                "billing": quota.billing(provider),
                "observed": observed.get(provider),
                **limit,
            }
        )
    return result


def report(quota_report: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """Provider rows plus the scope their observed usage covers: today's staff runs on this node.

    Pre: ``quota_report`` is the body of ``quota.report``.
    """
    from staff.runner_registry import get_runner  # noqa: PLC0415 - runner imports most of staff

    since = usage.today_iso()
    machine: str | None = None
    ledger: list[dict[str, Any]] | None = None
    try:
        runner = get_runner()
        machine = runner.machine
        ledger = runner.store.usage_by("provider", since)
    except (OSError, sqlite3.Error) as exc:
        log.warning("provider usage: run ledger unreadable (%s); observed usage is unknown", exc)
    plans = {
        row["provider"]: quota.QuotaSnapshot.from_dict(row["quota"])
        for row in quota_report["providers"]
        if row["quota"]
    }
    return {
        "observed_scope": {"source": "staff-run-ledger", "machine": machine, "since": since},
        "providers": rows(ledger=ledger, plans=plans, fleet=usage_snapshot.view(now), now=now),
    }
