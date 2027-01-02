"""Fleet blocked-share / tokens-per-completed measurement (#5685, lane ledger #5677).

Pure, DbC-validated measurement over ledger-like records (mappings with a
``status``/``outcome`` string, a token count, and an optional ``completed``
flag). Records may use ``tokens``/``total_tokens`` or ``input_tokens`` +
``output_tokens``. The module holds the #5685 baseline (24h to 2027-01-01
11:30 PT: 391 of 789 runs blocked, 22.5M of 39.3M recorded tokens) so a later
24h window can be re-measured against it with :func:`compare_to_baseline`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

BASELINE_24H: dict[str, int] = {
    "total_runs": 789,
    "blocked_runs": 391,
    "blocked_tokens": 22_500_000,
    "total_tokens": 39_300_000,
}
_BASELINE_KEYS = ("total_runs", "blocked_runs", "blocked_tokens", "total_tokens")
_COMPLETED_STATUSES = frozenset({"succeeded", "completed", "success", "done"})


def _require_count(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be int, got {type(value).__name__}")
    if value < 0 or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite non-negative int, got {value}")
    return value


def validate_baseline(baseline: Mapping[str, Any]) -> Mapping[str, Any]:
    """Pre: all baseline counts present, int, finite, non-negative, parts <= wholes."""
    if not isinstance(baseline, Mapping):
        raise TypeError(f"baseline must be a Mapping, got {type(baseline).__name__}")
    for key in _BASELINE_KEYS:
        if key not in baseline:
            raise ValueError(f"baseline missing {key}")
        _require_count(baseline[key], f"baseline[{key!r}]")
    if baseline["blocked_runs"] > baseline["total_runs"]:
        raise ValueError("baseline blocked_runs exceeds total_runs")
    if baseline["blocked_tokens"] > baseline["total_tokens"]:
        raise ValueError("baseline blocked_tokens exceeds total_tokens")
    return baseline


def _record_tokens(rec: Mapping[str, Any]) -> int:
    if "tokens" in rec:
        return _require_count(rec["tokens"], "tokens")
    if "total_tokens" in rec:
        return _require_count(rec["total_tokens"], "total_tokens")
    if "input_tokens" in rec or "output_tokens" in rec:
        return _require_count(rec.get("input_tokens", 0), "input_tokens") + _require_count(
            rec.get("output_tokens", 0), "output_tokens"
        )
    raise ValueError("record needs tokens, total_tokens, or input/output_tokens")


def _record_status(rec: Mapping[str, Any]) -> str:
    for key in ("status", "outcome", "result"):
        if key in rec:
            value = rec[key]
            if not isinstance(value, str):
                raise TypeError(f"record[{key!r}] must be str, got {type(value).__name__}")
            return value.strip().lower()
    raise ValueError("record needs status, outcome, or result")


def _is_blocked(status: str) -> bool:
    return status == "blocked" or status.startswith(("blocked:", "blocked_", "blocked "))


def _is_completed(rec: Mapping[str, Any], status: str) -> bool:
    if "completed" in rec and rec["completed"] is not None:
        if not isinstance(rec["completed"], bool):
            raise TypeError(f"record['completed'] must be bool, got {type(rec['completed']).__name__}")
        return rec["completed"]
    return status in _COMPLETED_STATUSES


def measure_window(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Measure blocked share and tokens per completed item over one window.

    Post: shares are ``None`` when their denominator is 0 (never 0.0/NaN);
    a blocked record is never counted as completed.
    """
    if isinstance(records, (str, bytes)) or not isinstance(records, Sequence):
        raise TypeError(f"records must be a Sequence of mappings, got {type(records).__name__}")
    total = blocked = completed = total_tokens = blocked_tokens = 0
    for rec in records:
        if not isinstance(rec, Mapping):
            raise TypeError(f"record must be a Mapping, got {type(rec).__name__}")
        status = _record_status(rec)
        tokens = _record_tokens(rec)
        completed_flag = _is_completed(rec, status)  # validate DbC even for blocked rows
        total += 1
        total_tokens += tokens
        if _is_blocked(status):
            blocked += 1
            blocked_tokens += tokens
        elif completed_flag:
            completed += 1
    return {
        "total_runs": total,
        "blocked_runs": blocked,
        "blocked_share": round(blocked / total, 6) if total else None,
        "total_tokens": total_tokens,
        "blocked_tokens": blocked_tokens,
        "blocked_token_share": round(blocked_tokens / total_tokens, 6) if total_tokens else None,
        "completed_items": completed,
        "tokens_per_completed_item": round(total_tokens / completed, 1) if completed else None,
    }


def compare_to_baseline(current: Mapping[str, Any], baseline: Mapping[str, Any] = BASELINE_24H) -> dict[str, Any]:
    """Compare a :func:`measure_window` result against the #5685 baseline.

    The baseline records no completed-item count, so the
    tokens-per-completed delta is ``None`` rather than invented.
    """
    validate_baseline(baseline)
    if not isinstance(current, Mapping):
        raise TypeError(f"current must be a Mapping, got {type(current).__name__}")
    for key in ("total_runs", "blocked_runs", "blocked_share", "tokens_per_completed_item"):
        if key not in current:
            raise ValueError(f"current missing {key} (pass a measure_window result)")
    _require_count(current["total_runs"], "current['total_runs']")
    _require_count(current["blocked_runs"], "current['blocked_runs']")
    if current["blocked_runs"] > current["total_runs"]:
        raise ValueError("current blocked_runs exceeds total_runs")
    for key in ("blocked_share", "tokens_per_completed_item"):
        value = current[key]
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise TypeError(f"current[{key!r}] must be a finite number or None")
            if value < 0:
                raise ValueError(f"current[{key!r}] must be non-negative")
    if current["blocked_share"] is not None and current["blocked_share"] > 1:
        raise ValueError("current blocked_share must be <= 1")
    baseline_share = baseline["blocked_runs"] / baseline["total_runs"] if baseline["total_runs"] else None
    # Recompute from counts so the delta is not skewed by the rounded stored share.
    current_share = (
        current["blocked_runs"] / current["total_runs"] if current["total_runs"] else current["blocked_share"]
    )
    return {
        "baseline": dict(baseline),
        "baseline_blocked_share": round(baseline_share, 6) if baseline_share is not None else None,
        "current_blocked_share": round(current_share, 6) if current_share is not None else None,
        "blocked_share_delta_pp": (
            round(100 * (current_share - baseline_share), 4)
            if current_share is not None and baseline_share is not None
            else None
        ),
        "baseline_blocked_token_share": (
            round(baseline["blocked_tokens"] / baseline["total_tokens"], 6) if baseline["total_tokens"] else None
        ),
        "current_tokens_per_completed_item": current["tokens_per_completed_item"],
        "tokens_per_completed_item_delta": None,
    }
