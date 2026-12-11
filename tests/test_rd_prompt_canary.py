"""TDD for #4975: native Codex Desktop /rd-prompt canary receipt.

RD#4969 covered the headless CLI surface only. A receipt from that
surface must never satisfy the native Desktop canary; validation is
fail-closed on surface, evidence, and operator provenance.
"""

from __future__ import annotations

from datetime import UTC

import pytest

from backend.rd_prompt_canary import (
    RECORDED_CANARY_PATH,
    RdPromptCanaryRefusal,
    is_rd_prompt_canary_satisfied,
    is_recorded_rd_prompt_canary_satisfied,
    load_rd_prompt_canary_receipts,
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


@pytest.mark.parametrize("bad_ref", [4975.0, True, "4975", None])
def test_non_int_issue_ref_is_refused(bad_ref: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt({**DESKTOP_RECEIPT, "issue_ref": bad_ref})


@pytest.mark.parametrize("bad_at", ["banana", "2026-12-10", "2026-12-10T01:30:00", "2026-12-10 01:30:00Z"])
def test_unparseable_or_naive_recorded_at_is_refused(bad_at: str) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt({**DESKTOP_RECEIPT, "recorded_at": bad_at})


def test_recorded_fixture_exists_and_does_not_yet_satisfy() -> None:
    # No native Desktop run has been recorded yet; the fixture must exist
    # so the canary state is explicit, and it must not claim satisfaction.
    assert RECORDED_CANARY_PATH.is_file()
    assert load_rd_prompt_canary_receipts() == []
    assert not is_recorded_rd_prompt_canary_satisfied()


def test_loader_reads_recorded_desktop_receipt(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import json

    path = tmp_path / "receipts.json"
    path.write_text(json.dumps([DESKTOP_RECEIPT]), encoding="utf-8")
    assert load_rd_prompt_canary_receipts(path) == [DESKTOP_RECEIPT]
    assert is_recorded_rd_prompt_canary_satisfied(path)


def test_future_dated_receipt_is_refused() -> None:
    from datetime import datetime

    future = {**DESKTOP_RECEIPT, "recorded_at": "2999-01-01T00:00:00Z"}
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(future)
    assert not is_rd_prompt_canary_satisfied([future])

    before = datetime(2026, 12, 10, 1, 0, 0, tzinfo=UTC)
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(dict(DESKTOP_RECEIPT), now=before)
    at_receipt = datetime(2026, 12, 10, 1, 30, 0, tzinfo=UTC)
    assert validate_rd_prompt_canary_receipt(dict(DESKTOP_RECEIPT), now=at_receipt).issue_ref == 4975


def test_non_mapping_receipt_is_refused_and_skipped() -> None:
    for junk in ["codex_desktop", 4975, None, ["codex_desktop"]]:
        with pytest.raises(RdPromptCanaryRefusal):
            validate_rd_prompt_canary_receipt(junk)  # type: ignore[arg-type]
    assert not is_rd_prompt_canary_satisfied(["junk", 42, None])  # type: ignore[arg-type]
    assert is_rd_prompt_canary_satisfied(["junk", dict(DESKTOP_RECEIPT)])  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_path", ["/etc/passwd", "C:\\secret.json", "../outside.json", "tests/../../outside.json"])
def test_non_repo_relative_evidence_path_is_refused(bad_path: str) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt({**DESKTOP_RECEIPT, "evidence_path": bad_path})


def test_loader_missing_or_malformed_fails_closed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    missing = tmp_path / "missing.json"
    with pytest.raises(RdPromptCanaryRefusal):
        load_rd_prompt_canary_receipts(missing)
    assert not is_recorded_rd_prompt_canary_satisfied(missing)

    malformed = tmp_path / "bad.json"
    malformed.write_text("{not json", encoding="utf-8")
    with pytest.raises(RdPromptCanaryRefusal):
        load_rd_prompt_canary_receipts(malformed)
    assert not is_recorded_rd_prompt_canary_satisfied(malformed)

    wrong_shape = tmp_path / "shape.json"
    wrong_shape.write_text('{"receipts": {}}', encoding="utf-8")
    with pytest.raises(RdPromptCanaryRefusal):
        load_rd_prompt_canary_receipts(wrong_shape)
    assert not is_recorded_rd_prompt_canary_satisfied(wrong_shape)
