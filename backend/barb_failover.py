"""Barb authority failover drill records: measurement without fabrication (#5173).

A drill record carries only raw, operator-observed timestamps. RTO/RPO are
always recomputed from those timestamps; a stored derived value that does
not match the recomputation is rejected as forged. Until a real, manually
authorised drill is recorded, status reports ``None`` for both measures --
never a simulated number. This module never schedules or runs a drill.
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("dashboard.barb_failover")

RECORD_ENV = "BARB_FAILOVER_RECORD"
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
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BarbFailoverRecordError(f"{field} must be valid UTF-8") from exc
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
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise BarbFailoverRecordError(f"{field} must be finite") from exc
    if not math.isfinite(numeric):
        raise BarbFailoverRecordError(f"{field} must be finite")
    if not math.isclose(numeric, recomputed, rel_tol=_REL_TOL, abs_tol=_ABS_TOL):
        raise BarbFailoverRecordError(f"{field}={value!r} does not match recomputed {recomputed!r} (forged record)")


def compute_measurements(record: dict[str, Any]) -> tuple[float, float]:
    """Recompute (RTO, RPO) minutes from raw timestamps only.

    Preconditions: all raw fields present and valid; ``dieter_go_ahead`` is
    exactly ``True``; ``authority_host`` and ``standby_host`` differ after
    stripping whitespace; timestamps are tz-aware with
    last_committed <= down <= standby_accepting.
    """
    if not isinstance(record, dict):
        raise BarbFailoverRecordError("record must be an object")
    if record.get("dieter_go_ahead") is not True:
        raise BarbFailoverRecordError("dieter_go_ahead must be True (manual-only drill)")
    authority_host = _require_str(record, "authority_host")
    standby_host = _require_str(record, "standby_host")
    if authority_host.strip() == standby_host.strip():
        raise BarbFailoverRecordError("standby_host must differ from authority_host")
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
    _check_derived(record, "rto_measured_minutes", rto)
    _check_derived(record, "rpo_measured_minutes", rpo)
    verified = dict(record)
    verified["rto_measured_minutes"] = rto
    verified["rpo_measured_minutes"] = rpo
    return verified


def _project_drill_scope(status: dict[str, Any]) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "rto_measured_minutes": status["rto_measured_minutes"],
        "rpo_measured_minutes": status["rpo_measured_minutes"],
        "drill_recorded": status["drill_recorded"],
    }
    if status.get("record_invalid"):
        scope["record_invalid"] = True
    return scope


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
    return _project_drill_scope(status)


def load_record_file(path: str) -> dict[str, Any] | None:
    """Load a drill record JSON file; missing file means no drill recorded.

    Fails closed when ``path`` points to a directory or non-regular file.
    """
    candidate = Path(path)
    if candidate.is_dir():
        raise BarbFailoverRecordError(f"record path is a directory: {path}")
    if not candidate.exists():
        return None
    if not candidate.is_file():
        raise BarbFailoverRecordError(f"record path is not a regular file: {path}")
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except RecursionError as exc:
        raise BarbFailoverRecordError(f"record JSON is too deeply nested: {path}") from exc
    if not isinstance(data, dict):
        raise BarbFailoverRecordError("record file must contain a JSON object")
    return data


def load_record_from_env() -> dict[str, Any] | None:
    """Load the drill record configured by ``BARB_FAILOVER_RECORD``, if set."""
    raw_path = os.environ.get(RECORD_ENV, "").strip()
    if not raw_path:
        return None
    return load_record_file(raw_path)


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


def status_from_env() -> dict[str, Any]:
    """`/barb/status` payload loaded from ``BARB_FAILOVER_RECORD``.

    Malformed, forged, unreadable, or directory record paths fail closed with
    null measures and ``record_invalid: True``.
    """
    try:
        return status_from_record(load_record_from_env())
    except (BarbFailoverRecordError, ValueError, OSError) as exc:
        log.warning("barb failover record invalid: %s", exc)
        payload = status_from_record(None)
        payload["record_invalid"] = True
        return payload


def drill_scope_from_env() -> dict[str, Any]:
    """Measured-drill fields for `rpo_scope()` loaded from ``BARB_FAILOVER_RECORD``."""
    return _project_drill_scope(status_from_env())
