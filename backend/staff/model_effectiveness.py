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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from contract_fields import require_nonempty_str as _require_str

# Codex logs jitter ``resets_at`` by ~1s inside one window; a real reset
# moves it forward by a window length (hours/days), far past this tolerance.
RESETS_AT_TOLERANCE = timedelta(minutes=5)

UNKNOWN_MODEL = "unknown"
OPENBOT_PROVIDER = "openbot"
OPENBOT_USAGE_ENV = "OPENBOT_USAGE_JSONL"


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
    source: str  # lane | openbot | staff
    finished: bool
    tokens: int | None
    terminal: bool = True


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


def _parse_stamp(value: Any, name: str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{name} must be an ISO timestamp") from exc
    else:
        raise TypeError(f"{name} must be a datetime or ISO string")
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return stamp


def _quota_drops(snapshots: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """Per-provider quota drop: same-window readings only, reset-aware (#5679 review).

    Readings are grouped by (provider, window); windows are never subtracted
    from each other. Within a window, ``resets_at`` moving forward by more
    than :data:`RESETS_AT_TOLERANCE` starts a new segment and only the
    latest segment counts, so a reset cannot produce a meaningless negative
    drop; smaller jitter (Codex logs report ±1s inside one window) does not.
    The provider drop is the largest qualifying
    window drop (the fullest consumption), or absent when no window has two
    readings in its latest segment.
    """
    by_window: dict[tuple[str, str], list[tuple[datetime, float, datetime | None]]] = {}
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
        stamp = _parse_stamp(snap.get("captured_at"), "captured_at")
        window_raw = snap.get("window")
        window = "" if window_raw is None else _require_str(window_raw, "window")
        resets_raw = snap.get("resets_at")
        resets_at = None if resets_raw is None else _parse_stamp(resets_raw, "resets_at")
        by_window.setdefault((provider, window), []).append((stamp, float(frac), resets_at))
    drops: dict[str, float] = {}
    for (provider, _window), readings in by_window.items():
        readings.sort(key=lambda r: r[0])
        segment = [readings[0]]
        for reading in readings[1:]:
            prev_resets, cur_resets = segment[-1][2], reading[2]
            if prev_resets is not None and cur_resets is not None and cur_resets - prev_resets > RESETS_AT_TOLERANCE:
                segment = [reading]
            else:
                segment.append(reading)
        if len(segment) >= 2:
            drop = round(segment[0][1] - segment[-1][1], 6)
            if provider not in drops or drop > drops[provider]:
                drops[provider] = drop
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
    sources = ["lane-ledger"] if any(e.source == "lane" for e in entries) else []
    if any(e.source == "openbot" for e in entries):
        sources.append("openbot")
    return _summarize(entries, _quota_drops(quota_snapshots), sources)


def _summarize(entries: list[_Entry], drops: dict[str, float], sources: list[str]) -> dict[str, Any]:
    groups: dict[tuple[str, str], list[_Entry]] = {}
    for entry in entries:
        groups.setdefault((entry.provider, entry.model), []).append(entry)
    rows: list[dict[str, Any]] = []
    for (provider, model), group in sorted(groups.items()):
        lanes = [e for e in group if e.source in ("lane", "staff")]
        turns = [e for e in group if e.source == "openbot"]
        finished = [e for e in group if e.finished and e.terminal]
        terminal = [e for e in group if e.terminal]
        tokenised_finished = [e for e in finished if e.tokens is not None]
        rows.append(
            {
                "provider": provider,
                "model": model,
                "lanes": len(lanes),
                "lanes_finished": sum(e.finished for e in lanes),
                "openbot_turns": len(turns),
                "openbot_finished": sum(e.finished for e in turns),
                "completion_rate": _rate(len(finished), len(terminal)),
                "tokens_total": sum(e.tokens for e in group if e.tokens is not None),
                "tokens_per_finished_lane": _rate(
                    sum(e.tokens for e in tokenised_finished if e.tokens is not None), len(tokenised_finished)
                ),
                "quota_drop": drops.get(provider),
            }
        )
    # Totals completion is terminal-only, like the per-row rate (#5679 review).
    terminal_total = sum(1 for e in entries if e.terminal)
    finished_total = sum(1 for e in entries if e.finished and e.terminal)
    totals = {
        "lanes": sum(r["lanes"] for r in rows),
        "openbot_turns": sum(r["openbot_turns"] for r in rows),
        "completion_rate": _rate(finished_total, terminal_total),
    }
    return {"rows": rows, "totals": totals, "sources": sources}


def quota_snapshots_from_sources(*, store: Any | None = None, codex_dirs: Any | None = None) -> list[dict[str, Any]]:
    """One reading per quota window from this node's sources (#5679 review).

    Uses :func:`staff.quota.history_snapshots`: Codex session-log history plus
    stored history (Claude included, via ``QuotaStore.history``). Each window
    contributes its own reading with ``remaining_fraction = 1 - used/100`` and
    its ``resets_at``, so drops compare like with like. Providers with no
    readable on-node source (all but Claude/Codex) yield no readings, so their
    ``quota_drop`` stays ``None`` rather than a fabricated value.
    """
    from staff import quota as quota_mod  # noqa: PLC0415 - keep module import light

    readings: list[dict[str, Any]] = []
    for snap in quota_mod.history_snapshots(store=store, codex_dirs=codex_dirs):
        for window in snap.windows:
            readings.append(
                {
                    "provider": snap.account,
                    "window": window.name,
                    "remaining_fraction": 1.0 - window.used_percent / 100.0,
                    "captured_at": snap.observed_at,
                    "resets_at": window.resets_at,
                }
            )
    return readings


def _coerce_since(since: Any) -> datetime | None:
    if since is None:
        return None
    if isinstance(since, datetime):
        stamp = since
    elif isinstance(since, str) and since.strip():
        stamp = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
    else:
        raise TypeError("since must be a datetime, ISO string, or None")
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _row_stamp(row: Mapping[str, Any]) -> datetime | None:
    for key in ("timestamp", "captured_at", "created_at", "observed_at", "ts"):
        raw = row.get(key)
        if raw is None:
            continue
        try:
            return _coerce_since(raw)
        except (TypeError, ValueError):
            return None
    return None


def _at_or_after(stamp: datetime | None, since: datetime | None) -> bool:
    return since is None or stamp is None or stamp >= since


def report_from_runs(
    runs: Iterable[Any],
    *,
    quota_snapshots: Iterable[Mapping[str, Any]] | None = None,
    since: Any = None,
    openbot_turns: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Report over staff run records (the ledger that exists on this node today).

    A run finished when its status is ``succeeded``; only terminal runs
    (succeeded/failed/cancelled/blocked) enter the completion denominator —
    queued/running never count as failures. ``since`` filters runs (by
    ``created_at`` when parseable), quota readings (by ``captured_at``) and
    OpenBot turns (by their timestamp when present). Quota readings default
    to this node's sources; pass explicitly to override (e.g. in tests).
    ``sources`` names only what actually contributed rows.
    """
    from staff.run_status import TERMINAL_STATUSES  # noqa: PLC0415 - avoid import cycle at module load

    since_dt = _coerce_since(since)
    entries: list[_Entry] = []
    for run in runs:
        created = _coerce_since(getattr(run, "created_at", None)) if getattr(run, "created_at", None) else None
        if not _at_or_after(created, since_dt):
            continue
        status = str(run.status)
        entries.append(
            _Entry(
                provider=_require_str(run.provider, "provider"),
                model=str(run.model).strip() if run.model and str(run.model).strip() else UNKNOWN_MODEL,
                source="staff",
                finished=status == "succeeded",
                tokens=_total_tokens({"input_tokens": run.input_tokens, "output_tokens": run.output_tokens}),
                terminal=status in TERMINAL_STATUSES,
            )
        )
    if openbot_turns is None:
        openbot_turns = openbot_turns_from_env()
    turn_rows = [r for r in openbot_turns if _at_or_after(_row_stamp(r), since_dt)]
    entries.extend(_openbot_entry(r) for r in turn_rows)
    if quota_snapshots is None:
        quota_snapshots = quota_snapshots_from_sources()
    snap_rows = [
        s for s in quota_snapshots if _at_or_after(_row_stamp(s) or _coerce_since(s.get("captured_at")), since_dt)
    ]
    sources: list[str] = []
    if any(e.source == "staff" for e in entries):
        sources.append("staff-runs")
    if turn_rows:
        sources.append("openbot")
    return _summarize(entries, _quota_drops(snap_rows), sources)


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
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{lineno}: invalid JSON in OpenBot usage file: {exc}") from exc
        try:
            _openbot_entry(row)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{path}:{lineno}: invalid OpenBot turn: {exc}") from exc
        turns.append(row)
    return turns
