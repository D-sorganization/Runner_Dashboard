"""Per-model effectiveness vs burn report (#5679, epic #5674).

The lane ledger (issue #5677) records lane sessions and quota snapshots but
does not cover OpenBot agent turns, which run outside lane sessions. This
module folds both sources into one pure report keyed by (provider, model):

* ``completion_rate`` — finished / observed, ``None`` with no observations.
* ``tokens_per_finished_lane`` — tokens over finished entries whose token
  totals were reported, ``None`` when no finished entry reported tokens.
* ``quota_drop`` — first-to-last ``remaining_fraction`` drop per provider
  over the snapshots supplied; ``None`` with fewer than two readings.

Design by Contract: token counts must be non-negative ints (``bool``, NaN,
inf and numeric strings are rejected), ``completed`` must be a real bool,
quota fractions must be finite and within [0, 1], and required names must be
non-empty strings. Inputs are plain mappings so the lane-ledger record shape
and a future OpenBot collector feed the same report without importing either.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

UNKNOWN_MODEL = "unknown"
OPENBOT_PROVIDER = "openbot"
OPENBOT_USAGE_ENV = "OPENBOT_USAGE_JSONL"


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_tokens(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int or None")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _total_tokens(row: Mapping[str, Any]) -> int | None:
    """Reported total, else input+output when both reported, else None."""
    total = _require_tokens(row.get("total_tokens"), "total_tokens")
    parts = [_require_tokens(row.get(k), k) for k in ("input_tokens", "output_tokens")]
    if total is not None and all(p is not None for p in parts) and total != sum(p for p in parts if p is not None):
        raise ValueError("total_tokens must equal input_tokens + output_tokens")
    if total is not None:
        return total
    return parts[0] + parts[1] if parts[0] is not None and parts[1] is not None else None


@dataclass(frozen=True)
class _Entry:
    provider: str
    model: str
    source: str  # lane | openbot
    finished: bool
    tokens: int | None


def _lane_entry(row: Mapping[str, Any]) -> _Entry:
    if not isinstance(row, Mapping):
        raise TypeError("lane session must be a mapping")
    exit_code = row.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        raise TypeError("exit_code must be an int")
    return _Entry(
        provider=_require_str(row.get("provider"), "provider"),
        model=_require_str(row.get("model"), "model"),
        source="lane",
        finished=exit_code == 0,
        tokens=_total_tokens(row),
    )


def _openbot_entry(row: Mapping[str, Any]) -> _Entry:
    if not isinstance(row, Mapping):
        raise TypeError("openbot turn must be a mapping")
    completed = row.get("completed")
    if not isinstance(completed, bool):
        raise TypeError("completed must be a bool")
    provider = row.get("provider")
    return _Entry(
        provider=OPENBOT_PROVIDER if provider is None else _require_str(provider, "provider"),
        model=_require_str(row.get("model"), "model"),
        source="openbot",
        finished=completed,
        tokens=_total_tokens(row),
    )


def _quota_drops(snapshots: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """Per-provider first-to-last remaining-fraction drop, by capture time."""
    by_provider: dict[str, list[tuple[datetime, float]]] = {}
    for snap in snapshots:
        if not isinstance(snap, Mapping):
            raise TypeError("quota snapshot must be a mapping")
        provider = _require_str(snap.get("provider"), "provider")
        frac = snap.get("remaining_fraction")
        if isinstance(frac, bool) or not isinstance(frac, (int, float)):
            raise TypeError("remaining_fraction must be a number")
        if math.isnan(float(frac)) or math.isinf(float(frac)):
            raise ValueError("remaining_fraction must be finite")
        if not 0.0 <= float(frac) <= 1.0:
            raise ValueError("remaining_fraction out of range [0.0, 1.0]")
        stamp_raw = snap.get("captured_at")
        if isinstance(stamp_raw, datetime):
            stamp = stamp_raw
        elif isinstance(stamp_raw, str):
            try:
                stamp = datetime.fromisoformat(stamp_raw.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("captured_at must be an ISO timestamp") from exc
        else:
            raise TypeError("captured_at must be a datetime or ISO string")
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("captured_at must be timezone-aware")
        by_provider.setdefault(provider, []).append((stamp, float(frac)))
    drops: dict[str, float] = {}
    for provider, readings in by_provider.items():
        if len(readings) >= 2:
            readings.sort(key=lambda r: r[0])
            drops[provider] = round(readings[0][1] - readings[-1][1], 6)
    return drops


def _rate(num: float, den: float) -> float | None:
    return round(num / den, 4) if den > 0 else None


def build_report(
    lane_sessions: Iterable[Mapping[str, Any]],
    openbot_turns: Iterable[Mapping[str, Any]] = (),
    *,
    quota_snapshots: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Effectiveness rows per (provider, model) over lane sessions + OpenBot turns.

    Pre: every entry satisfies the validators above; invalid input raises
    ``TypeError``/``ValueError`` rather than being silently dropped.
    """
    entries = [_lane_entry(r) for r in lane_sessions] + [_openbot_entry(r) for r in openbot_turns]
    drops = _quota_drops(quota_snapshots)
    groups: dict[tuple[str, str], list[_Entry]] = {}
    for entry in entries:
        groups.setdefault((entry.provider, entry.model), []).append(entry)
    rows: list[dict[str, Any]] = []
    for (provider, model), group in sorted(groups.items()):
        lanes = [e for e in group if e.source == "lane"]
        turns = [e for e in group if e.source == "openbot"]
        finished = [e for e in group if e.finished]
        tokenised_finished = [e for e in finished if e.tokens is not None]
        rows.append(
            {
                "provider": provider,
                "model": model,
                "lanes": len(lanes),
                "lanes_finished": sum(e.finished for e in lanes),
                "openbot_turns": len(turns),
                "openbot_finished": sum(e.finished for e in turns),
                "completion_rate": _rate(len(finished), len(group)),
                "tokens_total": sum(e.tokens for e in group if e.tokens is not None),
                "tokens_per_finished_lane": _rate(
                    sum(e.tokens for e in tokenised_finished if e.tokens is not None), len(tokenised_finished)
                ),
                "quota_drop": drops.get(provider),
            }
        )
    totals = {
        "lanes": sum(r["lanes"] for r in rows),
        "openbot_turns": sum(r["openbot_turns"] for r in rows),
        "completion_rate": _rate(
            sum(r["lanes_finished"] + r["openbot_finished"] for r in rows),
            sum(r["lanes"] + r["openbot_turns"] for r in rows),
        ),
    }
    return {"rows": rows, "totals": totals, "sources": ["lane-ledger", "openbot"]}


def quota_snapshots_from_sources() -> list[dict[str, Any]]:
    """Quota readings from this node's sources, in :func:`build_report` shape (#5679).

    Uses :func:`staff.quota.history_snapshots`: Codex session-log history plus
    the newest stored snapshot per plan account. ``remaining_fraction`` is
    ``1 - peak_used_percent/100`` of the snapshot's fullest window; snapshots
    with no window contribute nothing. Providers with no readable on-node
    source (all but Claude/Codex) yield no readings, so their ``quota_drop``
    stays ``None`` rather than a fabricated value.
    """
    from staff import quota as quota_mod  # noqa: PLC0415 - keep module import light

    readings: list[dict[str, Any]] = []
    for snap in quota_mod.history_snapshots():
        peak = snap.peak()
        if peak is None:
            continue
        readings.append(
            {
                "provider": snap.account,
                "remaining_fraction": 1.0 - peak.used_percent / 100.0,
                "captured_at": snap.observed_at,
            }
        )
    return readings


def report_from_runs(
    runs: Iterable[Any], *, quota_snapshots: Iterable[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """Report over staff run records (the ledger that exists on this node today).

    A run finished when its status is ``succeeded``; its model falls back to
    ``unknown`` when unset, matching the ``model`` usage grouping. Quota
    readings default to this node's sources (:func:`quota_snapshots_from_sources`);
    pass ``quota_snapshots`` explicitly to override (e.g. in tests).
    """
    sessions = []
    for run in runs:
        sessions.append(
            {
                "provider": run.provider,
                "model": run.model or UNKNOWN_MODEL,
                "exit_code": 0 if run.status == "succeeded" else 1,
                "input_tokens": run.input_tokens,
                "output_tokens": run.output_tokens,
            }
        )
    if quota_snapshots is None:
        quota_snapshots = quota_snapshots_from_sources()
    return build_report(sessions, openbot_turns_from_env(), quota_snapshots=quota_snapshots)


def openbot_turns_from_env(env: Mapping[str, str] | None = None, *, root: Path | None = None) -> list[dict[str, Any]]:
    """OpenBot turns from the JSONL file named by ``OPENBOT_USAGE_JSONL``, if any.

    An unset path, an absolute-path requirement failure, or a missing file
    yields no turns — this node simply has no OpenBot collector configured.
    A present file's lines are validated by :func:`build_report` callers via
    ``_openbot_entry``; malformed JSON raises rather than being skipped.
    """
    import json  # noqa: PLC0415 - keep module import light

    source = (env if env is not None else os.environ).get(OPENBOT_USAGE_ENV, "")
    if not source.strip():
        return []
    path = Path(source).expanduser()
    if root is not None:
        path = (root / path) if not path.is_absolute() else path
    if not path.is_file():
        return []
    turns: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            turns.append(json.loads(line))
    return turns
