"""TDD for #4975: native Codex Desktop /rd-prompt canary receipt.

RD#4969 covered the headless CLI surface only. A receipt from that
surface must never satisfy the native Desktop canary; validation is
fail-closed on surface, evidence, and operator provenance.
"""

from __future__ import annotations

import pytest

from backend.rd_prompt_canary import (
    RdPromptCanaryRefusal,
    is_rd_prompt_canary_satisfied,
    validate_rd_prompt_canary_receipt,
)

DESKTOP_RECEIPT = {
    "surface": "codex_desktop",
    "issue_ref": 4975,
    "operator": "muse-ogl-rd-1",
    "recorded_at": "2026-12-10T01:30:00Z",
    "evidence_path": "tests/fixtures/rd_prompt_canary_4975.json",
}


def test_valid_native_desktop_receipt_is_accepted() -> None:
    receipt = validate_rd_prompt_canary_receipt(dict(DESKTOP_RECEIPT))
    assert receipt.surface == "codex_desktop"
    assert receipt.issue_ref == 4975


def test_headless_cli_receipt_does_not_satisfy_desktop_canary() -> None:
    cli_receipt = {**DESKTOP_RECEIPT, "surface": "headless_cli"}
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(cli_receipt)
    assert not is_rd_prompt_canary_satisfied([cli_receipt])


def test_desktop_receipt_satisfies_canary() -> None:
    assert is_rd_prompt_canary_satisfied([dict(DESKTOP_RECEIPT)])


@pytest.mark.parametrize("field", ["operator", "recorded_at", "evidence_path"])
def test_receipt_without_provenance_is_refused(field: str) -> None:
    incomplete = {**DESKTOP_RECEIPT, field: "  "}
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(incomplete)


def test_receipt_for_wrong_issue_is_refused() -> None:
    wrong = {**DESKTOP_RECEIPT, "issue_ref": 4969}
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(wrong)
