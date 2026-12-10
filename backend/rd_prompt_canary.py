"""Fail-closed canary-receipt validation for the /rd-prompt lane (#4975).

RD#4969 covered the headless CLI surface only. This module records
whether a native Codex Desktop canary receipt exists; it never treats
a headless-CLI receipt (or an unattributed one) as satisfying the
Desktop canary. Validation performs no I/O and executes nothing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

CANARY_ISSUE_REF = 4975
DESKTOP_SURFACE = "codex_desktop"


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
) -> RdPromptCanaryReceipt:
    """Return the validated receipt or raise ``RdPromptCanaryRefusal``.

    Preconditions enforced fail-closed: the surface is exactly the
    native Desktop surface, the receipt is bound to #4975, and
    operator / recorded_at / evidence_path provenance is present.
    """
    surface = _require_text(receipt, "surface")
    if surface != DESKTOP_SURFACE:
        raise RdPromptCanaryRefusal(
            f"canary receipt surface {surface!r} is not the native "
            f"{DESKTOP_SURFACE!r} surface"
        )
    issue_ref = receipt.get("issue_ref")
    if issue_ref != CANARY_ISSUE_REF:
        raise RdPromptCanaryRefusal(
            f"canary receipt issue_ref {issue_ref!r} is not #{CANARY_ISSUE_REF}"
        )
    return RdPromptCanaryReceipt(
        surface=surface,
        issue_ref=issue_ref,
        operator=_require_text(receipt, "operator"),
        recorded_at=_require_text(receipt, "recorded_at"),
        evidence_path=_require_text(receipt, "evidence_path"),
    )


def is_rd_prompt_canary_satisfied(receipts: Iterable[Mapping[str, Any]]) -> bool:
    """True only when at least one receipt passes Desktop validation."""
    for receipt in receipts:
        try:
            validate_rd_prompt_canary_receipt(receipt)
        except RdPromptCanaryRefusal:
            continue
        return True
    return False
