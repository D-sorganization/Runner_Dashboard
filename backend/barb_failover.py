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
import stat
import unicodedata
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
_ALLOWED_RECORD_KEYS = frozenset(_RAW_FIELDS) | frozenset(_DERIVED_FIELDS)
MAX_RECORD_BYTES = 65_536


class BarbFailoverRecordError(ValueError):
    """A drill record failed precondition or recomputation checks."""


def _canonical_host(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().rstrip(".").strip().casefold()


def _check_allowed_keys(record: dict[str, Any]) -> None:
    unknown = set(record) - _ALLOWED_RECORD_KEYS
    if unknown:
        raise BarbFailoverRecordError(f"unknown fields: {sorted(str(k) for k in unknown)}")


def _validate_string_leaves(value: Any) -> None:
    stack: list[Any] = [value]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            try:
                cur.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise BarbFailoverRecordError("record strings must be valid UTF-8") from exc
        elif isinstance(cur, dict):
            stack.extend(cur.keys())
            stack.extend(cur.values())
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)


def _reject_non_finite(name: str) -> Any:
    raise BarbFailoverRecordError(f"non-finite JSON constant: {name}")


def _require_str(record: dict[str, Any], field: str) -> str:
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, str) or not value.strip():
        raise BarbFailoverRecordError(f"{field} must be a non-empty string")
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value):
        raise BarbFailoverRecordError(f"{field} must not contain control characters")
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
    return 0.0 if minutes == 0 else minutes


def _check_derived(record: dict[str, Any], field: str, recomputed: float) -> None:
    value = record.get(field)
    if type(value) is int:
        try:
            numeric = float(value)
        except OverflowError as exc:
            raise BarbFailoverRecordError(f"{field} must be finite") from exc
    elif type(value) is float:
        numeric = value
    else:
        raise BarbFailoverRecordError(f"{field} must be a number")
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
    _check_allowed_keys(record)
    _validate_string_leaves(record)
    if record.get("dieter_go_ahead") is not True:
        raise BarbFailoverRecordError("dieter_go_ahead must be True (manual-only drill)")
    authority_host = _canonical_host(_require_str(record, "authority_host"))
    standby_host = _canonical_host(_require_str(record, "standby_host"))
    if not authority_host or not standby_host:
        raise BarbFailoverRecordError("host must be a non-empty string")
    if authority_host == standby_host:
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


def load_record_file(path: str | Path) -> dict[str, Any] | None:
    """Load a drill record JSON file; missing file means no drill recorded.

    Fails closed on symlinks, non-regular files (directories, FIFOs,
    devices), files over ``MAX_RECORD_BYTES``, non-finite JSON constants,
    unknown keys, or strings that are not valid UTF-8.
    """
    candidate = Path(path)
    if candidate.is_dir() and not candidate.is_symlink():
        raise BarbFailoverRecordError(f"record path is a directory: {path}")
    if candidate.is_symlink():
        raise BarbFailoverRecordError(f"record path is a symbolic link: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(candidate, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BarbFailoverRecordError(f"record path cannot be opened: {path}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise BarbFailoverRecordError(f"record path is not a regular file: {path}")
        if info.st_size > MAX_RECORD_BYTES:
            raise BarbFailoverRecordError(f"record file exceeds {MAX_RECORD_BYTES} bytes: {path}")
        chunks: list[bytes] = []
        remaining = MAX_RECORD_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except BarbFailoverRecordError:
        raise
    except OSError as exc:
        raise BarbFailoverRecordError(f"record path cannot be read: {path}") from exc
    finally:
        os.close(fd)
    if len(raw) > MAX_RECORD_BYTES:
        raise BarbFailoverRecordError(f"record file exceeds {MAX_RECORD_BYTES} bytes: {path}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BarbFailoverRecordError(f"record file is not valid UTF-8: {path}") from exc
    try:
        data = json.loads(text, parse_constant=_reject_non_finite)
    except BarbFailoverRecordError:
        raise
    except RecursionError as exc:
        raise BarbFailoverRecordError(f"record JSON is too deeply nested: {path}") from exc
    except ValueError as exc:
        raise BarbFailoverRecordError(f"record JSON is invalid: {path}") from exc
    if not isinstance(data, dict):
        raise BarbFailoverRecordError("record file must contain a JSON object")
    _check_allowed_keys(data)
    _validate_string_leaves(data)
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
