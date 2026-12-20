"""Barb authority failover drill records: measurement without fabrication (#5173).

A drill record carries only raw, operator-observed timestamps. RTO/RPO are
always recomputed from those timestamps; a stored derived value that does
not match the recomputation is rejected as forged. Until a real, manually
authorised drill is recorded, status reports ``None`` for both measures --
never a simulated number. This module never schedules or runs a drill.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

RUNBOOK_PATH = "docs/operations/barb-authority-failover.md"
SCRIPT_PATH = "scripts/barb_failover.py"

_MAX_MEASURE_MINUTES = 7 * 24 * 60.0  # a week; longer hints at a bad clock
_REL_TOL = 1e-9
_ABS_TOL = 1e-9

_RAW_FIELDS = (
    "authority_host",
    "standby_host",
    "authority_down_at",
    "standby_accepting_at",
    "last_committed_at_before_down",
    "operator",
    "dieter_go_ahead",
)
_DERIVED_FIELDS = ("rto_measured_minutes", "rpo_measured_minutes")


class BarbFailoverRecordError(ValueError):
    """A drill record failed precondition or recomputation checks."""


def _require_str(record: dict[str, Any], field: str) -> str:
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, str) or not value.strip():
        raise BarbFailoverRecordError(f"{field} must be a non-empty string")
    return value


def _parse_ts(record: dict[str, Any], field: str) -> datetime:
    raw = _require_str(record, field)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BarbFailoverRecordError(f"{field} is not ISO-8601: {raw!r}") from exc
    if parsed.tzinfo is None:
        raise BarbFailoverRecordError(f"{field} must carry a timezone")
    return parsed


def _minutes(delta_seconds: float, field: str) -> float:
    if isinstance(delta_seconds, bool) or not math.isfinite(delta_seconds):
        raise BarbFailoverRecordError(f"{field} must be finite")
    minutes = delta_seconds / 60.0
    if minutes < 0 or minutes > _MAX_MEASURE_MINUTES:
        raise BarbFailoverRecordError(f"{field} out of range: {minutes}")
    return minutes


def _check_derived(record: dict[str, Any], field: str, recomputed: float) -> None:
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BarbFailoverRecordError(f"{field} must be a number")
    if not math.isfinite(float(value)):
        raise BarbFailoverRecordError(f"{field} must be finite")
    if not math.isclose(float(value), recomputed, rel_tol=_REL_TOL, abs_tol=_ABS_TOL):
        raise BarbFailoverRecordError(f"{field}={value!r} does not match recomputed {recomputed!r} (forged record)")


def compute_measurements(record: dict[str, Any]) -> tuple[float, float]:
    """Recompute (RTO, RPO) minutes from raw timestamps only.

    Preconditions: all raw fields present and valid; ``dieter_go_ahead`` is
    exactly ``True``; timestamps are tz-aware with
    last_committed <= down <= standby_accepting.
    """
    if not isinstance(record, dict):
        raise BarbFailoverRecordError("record must be an object")
    if record.get("dieter_go_ahead") is not True:
        raise BarbFailoverRecordError("dieter_go_ahead must be True (manual-only drill)")
    _require_str(record, "authority_host")
    _require_str(record, "standby_host")
    _require_str(record, "operator")
    down = _parse_ts(record, "authority_down_at")
    accepting = _parse_ts(record, "standby_accepting_at")
    last_committed = _parse_ts(record, "last_committed_at_before_down")
    rto = _minutes((accepting - down).total_seconds(), "rto_measured_minutes")
    rpo = _minutes((down - last_committed).total_seconds(), "rpo_measured_minutes")
    return rto, rpo


def build_record(**raw: Any) -> dict[str, Any]:
    """Build a record from raw fields, deriving RTO/RPO by recomputation."""
    unknown = set(raw) - set(_RAW_FIELDS)
    if unknown:
        raise BarbFailoverRecordError(f"unknown fields: {sorted(unknown)}")
    missing = [f for f in _RAW_FIELDS if f not in raw]
    if missing:
        raise BarbFailoverRecordError(f"missing fields: {missing}")
    record = {f: raw[f] for f in _RAW_FIELDS}
    rto, rpo = compute_measurements(record)
    record["rto_measured_minutes"] = rto
    record["rpo_measured_minutes"] = rpo
    return record


def verify_record(record: dict[str, Any]) -> dict[str, Any]:
    """Validate a stored record, recomputing derived values (forgery check)."""
    if not isinstance(record, dict):
        raise BarbFailoverRecordError("record must be an object")
    rto, rpo = compute_measurements(record)
    for field in _RAW_FIELDS:
        if field not in record:
            raise BarbFailoverRecordError(f"missing field: {field}")
    _check_derived(record, "rto_measured_minutes", rto)
    _check_derived(record, "rpo_measured_minutes", rpo)
    verified = dict(record)
    verified["rto_measured_minutes"] = rto
    verified["rpo_measured_minutes"] = rpo
    return verified


def drill_scope_from_record(record: dict[str, Any] | None) -> dict[str, Any]:
    """Measured-drill fields for status payloads; nulls until verified."""
    try:
        status = status_from_record(record)
    except BarbFailoverRecordError:
        return {
            "rto_measured_minutes": None,
            "rpo_measured_minutes": None,
            "drill_recorded": False,
            "record_invalid": True,
        }
    return {
        "rto_measured_minutes": status["rto_measured_minutes"],
        "rpo_measured_minutes": status["rpo_measured_minutes"],
        "drill_recorded": status["drill_recorded"],
    }


def load_record_file(path: str) -> dict[str, Any] | None:
    """Load a drill record JSON file; missing file means no drill recorded."""
    import json
    from pathlib import Path

    candidate = Path(path)
    if not candidate.is_file():
        return None
    data = json.loads(candidate.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise BarbFailoverRecordError("record file must contain a JSON object")
    return data


def status_from_record(record: dict[str, Any] | None) -> dict[str, Any]:
    """`/barb/status` payload: null measures until a verified drill exists."""
    base: dict[str, Any] = {
        "rto_measured_minutes": None,
        "rpo_measured_minutes": None,
        "drill_recorded": False,
        "manual_only": True,
        "auto_promotion": False,
        "runbook": RUNBOOK_PATH,
        "script": SCRIPT_PATH,
    }
    if record is None:
        return base
    verified = verify_record(record)
    base.update(
        rto_measured_minutes=verified["rto_measured_minutes"],
        rpo_measured_minutes=verified["rpo_measured_minutes"],
        drill_recorded=True,
        authority_host=verified["authority_host"],
        standby_host=verified["standby_host"],
        recorded_at=verified["standby_accepting_at"],
    )
    return base
