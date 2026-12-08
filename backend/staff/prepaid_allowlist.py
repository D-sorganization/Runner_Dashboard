"""Flexible prepaid fixed-budget allowlist (issue #4991).

Prepaid providers (SubQ today) bill against a pre-purchased balance instead of a
subscription plan window, so the plan-window quota check cannot gate them. This
module maps provider ids to a fixed daily USD budget from
``config/staff_prepaid_allowlist.json`` (override with ``STAFF_PREPAID_ALLOWLIST``).

Resolution: an exact provider id wins; otherwise the lexicographically first
``fnmatch`` glob pattern that matches. Any missing, unreadable, malformed or
non-positive entry fails closed — an unlisted provider is never dispatchable.
"""

from __future__ import annotations

import fnmatch
import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "staff-prepaid-allowlist.v1"
_ALLOWLIST_ENV = "STAFF_PREPAID_ALLOWLIST"
_REPO_ALLOWLIST = Path(__file__).resolve().parents[2] / "config" / "staff_prepaid_allowlist.json"


@dataclass(frozen=True)
class Allowance:
    """One allowlist row: an id or glob plus its fixed daily (and optional per-run) budget."""

    pattern: str
    usd_per_day: float
    usd_per_run: float = 0.0


def _number(value: Any, *, positive: bool) -> float | None:
    # ``bool`` is an ``int`` subclass; a JSON ``true`` must never be read as a budget.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    amount = float(value)
    if positive and amount <= 0:
        return None
    if not positive and amount < 0:
        return None
    return amount


def _resolve_path(path: Path | str | None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    override = os.environ.get(_ALLOWLIST_ENV, "").strip()
    return Path(override).expanduser() if override else _REPO_ALLOWLIST


@lru_cache(maxsize=8)
def _load(path: str) -> tuple[Allowance, ...]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(raw, dict):
        return ()
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        return ()
    entries: list[Allowance] = []
    for pattern, body in providers.items():
        if not isinstance(pattern, str) or not pattern.strip() or not isinstance(body, dict):
            continue
        usd_per_day = _number(body.get("usd_per_day"), positive=True)
        if usd_per_day is None:
            continue
        usd_per_run = 0.0
        if "usd_per_run" in body:
            parsed = _number(body["usd_per_run"], positive=False)
            if parsed is None:
                continue
            usd_per_run = parsed
        entries.append(Allowance(pattern=pattern, usd_per_day=usd_per_day, usd_per_run=usd_per_run))
    return tuple(entries)


def clear_allowlist_cache() -> None:
    """Drop cached allowlist files (tests and config reloads)."""
    _load.cache_clear()


def allowance_for(provider: str, *, path: Path | str | None = None) -> Allowance | None:
    """Return the matching allowance, or ``None`` when the provider is not listed (fail closed)."""
    entries = _load(str(_resolve_path(path).resolve()))
    name = provider.strip().lower()
    for entry in entries:
        if entry.pattern.lower() == name:
            return entry
    for entry in sorted(entries, key=lambda item: item.pattern):
        if fnmatch.fnmatchcase(name, entry.pattern.lower()):
            return entry
    return None


def check(provider: str, spent: float, *, path: Path | str | None = None) -> tuple[bool, str]:
    """(ok, reason) for spending more on a prepaid provider today.

    Post: ok is False when the provider is unlisted, the daily budget is already
    reached, or one more run (``usd_per_run``) would cross the daily budget.
    """
    allowance = allowance_for(provider, path=path)
    if allowance is None:
        return False, f"{provider}: not in the prepaid allowlist"
    spent_usd = float(spent)
    if spent_usd >= allowance.usd_per_day:
        return False, (
            f"{provider}: prepaid daily budget ${allowance.usd_per_day:.2f} "
            f"reached (spent ${spent_usd:.2f})"
        )
    if allowance.usd_per_run > 0 and spent_usd + allowance.usd_per_run > allowance.usd_per_day:
        return False, (
            f"{provider}: next run (${allowance.usd_per_run:.2f}) would exceed "
            f"prepaid daily budget ${allowance.usd_per_day:.2f}"
        )
    return True, f"{provider}: ${spent_usd:.2f} of ${allowance.usd_per_day:.2f} prepaid budget spent today"
