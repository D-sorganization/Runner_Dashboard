"""Fail-closed canary-receipt validation for the /rd-prompt lane (#4975).

RD#4969 covered the headless CLI surface only. This module records
whether a native Codex Desktop canary receipt exists; it never treats
a headless-CLI receipt (or an unattributed one) as satisfying the
Desktop canary. Validation performs no I/O and executes nothing.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

CANARY_ISSUE_REF = 4975
DESKTOP_SURFACE = "codex_desktop"
RECORDED_CANARY_PATH = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "rd_prompt_canary_4975.json"


class RdPromptCanaryRefusal(ValueError):
    """Raised when a receipt cannot satisfy the native Desktop canary."""


@dataclass(frozen=True)
class RdPromptCanaryReceipt:
    surface: str
    issue_ref: int
    operator: str
    recorded_at: str
    evidence_path: str


def _require_text(receipt: Mapping[str, Any], field: str) -> str:
    value = receipt.get(field)
    if not isinstance(value, str) or not value.strip():
        raise RdPromptCanaryRefusal(f"canary receipt missing or blank: {field}")
    return value.strip()


def validate_rd_prompt_canary_receipt(
    receipt: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> RdPromptCanaryReceipt:
    """Return the validated receipt or raise ``RdPromptCanaryRefusal``.

    Preconditions enforced fail-closed: the surface is exactly the
    native Desktop surface, the receipt is bound to #4975, and
    operator / recorded_at / evidence_path provenance is present.
    A receipt recorded after ``now`` (default: current UTC time)
    cannot describe a run that has happened, so it is refused.
    """
    if not isinstance(receipt, Mapping):
        raise RdPromptCanaryRefusal(f"canary receipt is not a mapping: {type(receipt).__name__}")
    surface = _require_text(receipt, "surface")
    if surface != DESKTOP_SURFACE:
        raise RdPromptCanaryRefusal(f"canary receipt surface {surface!r} is not the native {DESKTOP_SURFACE!r} surface")
    issue_ref = receipt.get("issue_ref")
    if type(issue_ref) is not int or issue_ref != CANARY_ISSUE_REF:
        raise RdPromptCanaryRefusal(f"canary receipt issue_ref {issue_ref!r} is not #{CANARY_ISSUE_REF}")
    recorded_at = _require_text(receipt, "recorded_at")
    recorded_dt = _require_aware_timestamp(recorded_at)
    current = datetime.now(UTC) if now is None else now
    if current.tzinfo is None:
        raise RdPromptCanaryRefusal("canary validation now has no timezone")
    if recorded_dt > current:
        raise RdPromptCanaryRefusal(f"canary receipt recorded_at {recorded_at!r} is in the future")
    return RdPromptCanaryReceipt(
        surface=surface,
        issue_ref=issue_ref,
        operator=_require_text(receipt, "operator"),
        recorded_at=recorded_at,
        evidence_path=_require_repo_relative_evidence_path(receipt),
    )


def _require_aware_timestamp(value: str) -> datetime:
    if "T" not in value:
        raise RdPromptCanaryRefusal(f"canary receipt recorded_at {value!r} is not an ISO-8601 datetime")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RdPromptCanaryRefusal(f"canary receipt recorded_at {value!r} is not ISO-8601") from exc
    if parsed.tzinfo is None:
        raise RdPromptCanaryRefusal(f"canary receipt recorded_at {value!r} has no timezone")
    return parsed


def _require_repo_relative_evidence_path(receipt: Mapping[str, Any]) -> str:
    value = _require_text(receipt, "evidence_path")
    for pure in (PurePosixPath(value), PureWindowsPath(value)):
        if pure.is_absolute() or ".." in pure.parts:
            raise RdPromptCanaryRefusal(f"canary receipt evidence_path {value!r} is not repo-relative")
    return value


def is_rd_prompt_canary_satisfied(
    receipts: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> bool:
    """True only when at least one receipt passes Desktop validation."""
    for receipt in receipts:
        try:
            validate_rd_prompt_canary_receipt(receipt, now=now)
        except RdPromptCanaryRefusal:
            continue
        return True
    return False


def load_rd_prompt_canary_receipts(path: Path | None = None) -> list[Mapping[str, Any]]:
    """Load recorded receipts from ``path`` (default: the #4975 fixture).

    Accepts a bare JSON list or ``{"receipts": [...]}``. Missing,
    malformed, or wrongly-shaped files raise ``RdPromptCanaryRefusal``
    so callers fail closed instead of guessing.
    """
    target = RECORDED_CANARY_PATH if path is None else path
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RdPromptCanaryRefusal(f"canary receipt file unreadable: {target}") from exc
    receipts = raw.get("receipts") if isinstance(raw, Mapping) else raw
    if not isinstance(receipts, list) or not all(isinstance(item, Mapping) for item in receipts):
        raise RdPromptCanaryRefusal(f"canary receipt file has wrong shape: {target}")
    return list(receipts)


def is_recorded_rd_prompt_canary_satisfied(path: Path | None = None) -> bool:
    """True only when the recorded fixture holds a valid Desktop receipt."""
    try:
        receipts = load_rd_prompt_canary_receipts(path)
    except RdPromptCanaryRefusal:
        return False
    return is_rd_prompt_canary_satisfied(receipts)
