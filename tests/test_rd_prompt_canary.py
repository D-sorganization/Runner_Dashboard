"""TDD for #4975: native Codex Desktop /rd-prompt canary receipt.

RD#4969 covered the headless CLI surface only. A receipt from that
surface must never satisfy the native Desktop canary, even when
relabelled; validation is fail-closed on the desktop client
attestation, transcript-digest binding, explicit verdict, closed
schema, duplicate pass windows, evidence, and operator provenance.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from backend.rd_prompt_canary import (
    CANARY_WINDOW,
    RECORDED_CANARY_PATH,
    RdPromptCanaryRefusal,
    is_rd_prompt_canary_satisfied,
    is_recorded_rd_prompt_canary_satisfied,
    load_rd_prompt_canary_receipts,
    validate_rd_prompt_canary_receipt,
)

RECEIPT_NOW = datetime(2026, 12, 10, 1, 35, tzinfo=UTC)

# Spec section 4 names this file for the captured desktop transcript, so the
# base receipt binds the artifact the human capture actually produces.
TRANSCRIPT_EVIDENCE_PATH = "tests/fixtures/rd_prompt_canary_4975_transcript.txt"

DESKTOP_RECEIPT: dict[str, Any] = {
    "schema": "rd_prompt_canary.v1",
    "client": "codex_desktop",
    "client_version": "25.12.08",
    "prompt_id": "rd-prompt",
    "transcript_sha256": "a" * 64,
    "surface": "codex_desktop",
    "issue_ref": 4975,
    "operator": "muse-ogl-rd-1",
    "recorded_at": "2026-12-10T01:30:00Z",
    "evidence_path": TRANSCRIPT_EVIDENCE_PATH,
    "started_at": "2026-12-10T01:00:00Z",
    "finished_at": "2026-12-10T01:25:00Z",
    "verdict": "pass",
}


def receipt(**overrides: Any) -> dict[str, Any]:
    return {**DESKTOP_RECEIPT, **overrides}


def validate(**overrides: Any) -> Any:
    return validate_rd_prompt_canary_receipt(receipt(**overrides), now=RECEIPT_NOW)


def test_valid_native_desktop_receipt_is_accepted() -> None:
    validated = validate()
    assert validated.schema == "rd_prompt_canary.v1"
    assert validated.client == "codex_desktop"
    assert validated.surface == "codex_desktop"
    assert validated.prompt_id == "rd-prompt"
    assert validated.verdict == "pass"
    assert validated.issue_ref == 4975


def test_headless_cli_receipt_does_not_satisfy_desktop_canary() -> None:
    cli_receipt = receipt(client="codex_cli", surface="headless_cli")
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(cli_receipt, now=RECEIPT_NOW)
    assert not is_rd_prompt_canary_satisfied([cli_receipt], now=RECEIPT_NOW)


def test_headless_receipt_relabeled_as_desktop_is_refused() -> None:
    # RD#4969 shape running on the CLI relabelled desktop-side: the
    # client attestation and the surface must both say desktop, so a
    # single-field relabel fails and is never satisfied first-wins.
    for forged in (receipt(client="codex_cli"), receipt(surface="codex_cli")):
        with pytest.raises(RdPromptCanaryRefusal):
            validate_rd_prompt_canary_receipt(forged, now=RECEIPT_NOW)
        assert not is_rd_prompt_canary_satisfied([forged], now=RECEIPT_NOW)


def test_desktop_receipt_satisfies_canary() -> None:
    assert is_rd_prompt_canary_satisfied([receipt()], now=RECEIPT_NOW)


def test_non_pass_verdict_never_satisfies() -> None:
    # An honestly recorded desktop *fail* is a valid receipt but does
    # not satisfy the canary.
    assert validate(verdict="fail").verdict == "fail"
    assert not is_rd_prompt_canary_satisfied([receipt(verdict="fail")], now=RECEIPT_NOW)


@pytest.mark.parametrize("field", sorted(DESKTOP_RECEIPT))
def test_missing_required_field_is_refused(field: str) -> None:
    incomplete = receipt()
    del incomplete[field]
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(incomplete, now=RECEIPT_NOW)


@pytest.mark.parametrize("field", ["operator", "recorded_at", "evidence_path"])
def test_receipt_without_provenance_is_refused(field: str) -> None:
    incomplete = receipt(**{field: "  "})
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(incomplete, now=RECEIPT_NOW)


@pytest.mark.parametrize(
    "field",
    [
        "client_version",
        "transcript_sha256",
        "evidence_path",
        "started_at",
        "finished_at",
        "recorded_at",
        "operator",
    ],
)
@pytest.mark.parametrize("wrapper", [lambda v: f" {v}", lambda v: f"{v} ", lambda v: f"\t{v}\n"])
def test_whitespace_padded_text_field_is_refused(field: str, wrapper: Any) -> None:
    # The closed schema is canonical: exact-addressed fields (schema,
    # verdict, client, surface, prompt_id) already refuse surrounding
    # whitespace instead of normalizing it away, so the free-text and
    # digest/timestamp fields must refuse it too rather than silently
    # strip-and-accept a non-canonical record.
    padded = receipt(**{field: wrapper(str(DESKTOP_RECEIPT[field]))})
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(padded, now=RECEIPT_NOW)
    assert not is_rd_prompt_canary_satisfied([padded], now=RECEIPT_NOW)


def test_receipt_for_wrong_issue_is_refused() -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(issue_ref=4969)


@pytest.mark.parametrize("bad_ref", [4975.0, True, "4975", None])
def test_non_int_issue_ref_is_refused(bad_ref: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(issue_ref=bad_ref)


@pytest.mark.parametrize("bad_schema", ["rd_prompt_canary.v2", "codex_desktop", "RD_PROMPT_CANARY.V1"])
def test_unknown_schema_is_refused(bad_schema: str) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(schema=bad_schema)


@pytest.mark.parametrize("bad_client", [None, 123, True, "Codex_Desktop", "codex_cli", "desktop"])
def test_client_must_be_exact_desktop_attestation(bad_client: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(client=bad_client)


@pytest.mark.parametrize("bad_version", [True, 123, None, "", "   "])
def test_client_version_must_be_non_blank_string(bad_version: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(client_version=bad_version)


@pytest.mark.parametrize("bad_prompt", ["rd-prompt ", "other-prompt", True, 4975, None])
def test_prompt_id_must_be_canary_prompt(bad_prompt: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(prompt_id=bad_prompt)


@pytest.mark.parametrize("bad_digest", ["xyz", "A" * 64, "a" * 63, "a" * 65, "g" * 64, "", 42, None])
def test_transcript_digest_must_be_canonical_lowercase_hex(bad_digest: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(transcript_sha256=bad_digest)


@pytest.mark.parametrize("bad_verdict", [True, False, 1, 0, None, "PASS", "Pass", "passed"])
def test_verdict_must_be_exact_pass_or_fail(bad_verdict: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(verdict=bad_verdict)


@pytest.mark.parametrize("bad_at", ["banana", "2026-12-10", "2026-12-10T01:30:00", "2026-12-10 01:30:00Z"])
def test_unparseable_or_naive_recorded_at_is_refused(bad_at: str) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(recorded_at=bad_at)


@pytest.mark.parametrize("field", ["started_at", "finished_at"])
@pytest.mark.parametrize("bad_at", ["banana", "2026-12-10T01:00:00", "2026-12-10 01:00:00Z", "99999-01-01T00:00:00Z"])
def test_unparseable_or_naive_window_timestamp_is_refused(field: str, bad_at: str) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(**{field: bad_at})


@pytest.mark.parametrize("field", ["started_at", "finished_at", "recorded_at"])
@pytest.mark.parametrize("bad_at", [float("nan"), float("inf"), 10**30, True])
def test_non_string_timestamp_is_refused_typed(field: str, bad_at: object) -> None:
    # Oversized ints and NaN/inf never reach datetime coercion, so no
    # OverflowError / ValueError escapes the typed contract.
    with pytest.raises(RdPromptCanaryRefusal):
        validate(**{field: bad_at})


def test_window_must_be_ordered() -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(started_at="2026-12-10T01:25:00Z", finished_at="2026-12-10T01:00:00Z")


def test_future_window_is_refused_beyond_small_skew() -> None:
    near = (RECEIPT_NOW + timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (
        validate(
            started_at="2026-12-10T01:31:00Z",
            finished_at=near,
            recorded_at="2026-12-10T01:35:00Z",
        ).verdict
        == "pass"
    )
    far = (RECEIPT_NOW + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with pytest.raises(RdPromptCanaryRefusal):
        validate(started_at="2026-12-10T01:31:00Z", finished_at=far)
    with pytest.raises(RdPromptCanaryRefusal):
        validate(finished_at="2999-01-01T00:00:00Z")


@pytest.mark.parametrize(
    "recorded_at",
    [
        "2020-01-01T00:00:00Z",
        "2026-12-10T00:59:00Z",
        "2026-12-10T01:10:00Z",
    ],
)
def test_recorded_before_run_finished_beyond_skew_is_refused(recorded_at: str) -> None:
    # A receipt cannot be recorded before the run it attests has
    # finished (beyond the small clock skew): recorded_at is
    # provenance, so a record predating its own run window is
    # incoherent and must never satisfy, however recent the window is.
    with pytest.raises(RdPromptCanaryRefusal):
        validate(recorded_at=recorded_at)
    assert not is_rd_prompt_canary_satisfied([receipt(recorded_at=recorded_at)], now=RECEIPT_NOW)


def test_recorded_within_skew_before_finished_is_accepted() -> None:
    # Positive control: the future-skew allowance on the run window
    # must stay reachable — a recording a few minutes before the
    # claimed finish (client clock ahead of the operator clock) is
    # within skew and still validates.
    assert validate(recorded_at="2026-12-10T01:21:00Z").verdict == "pass"


def test_recorded_at_run_finish_is_accepted() -> None:
    assert validate(recorded_at="2026-12-10T01:25:00Z").verdict == "pass"


def test_recorded_at_near_datetime_max_offset_does_not_overflow() -> None:
    # recorded_at keeps its own UTC offset, so adding the skew to it can
    # leave the datetime range even though it is before ``now``.
    near_max = receipt(
        recorded_at="9999-12-31T23:59:00+14:00",
        started_at="9999-12-31T09:00:00Z",
        finished_at="9999-12-31T09:30:00Z",
    )
    validated = validate_rd_prompt_canary_receipt(near_max, now=datetime(9999, 12, 31, 23, 0, tzinfo=UTC))
    assert validated.verdict == "pass"


@pytest.mark.parametrize("age_days", [31, 400])
def test_stale_window_beyond_canary_window_is_refused(age_days: int) -> None:
    end = RECEIPT_NOW - timedelta(days=age_days)
    start = end - timedelta(minutes=25)
    with pytest.raises(RdPromptCanaryRefusal):
        validate(
            started_at=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            finished_at=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            recorded_at=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )


def test_recent_window_inside_canary_window_is_accepted() -> None:
    end = RECEIPT_NOW - timedelta(days=29)
    start = end - timedelta(minutes=25)
    validated = validate(
        started_at=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        finished_at=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        recorded_at=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    assert validated.prompt_id == "rd-prompt"


def test_closed_schema_refuses_unknown_fields() -> None:
    # A future field needs a schema bump, never silent acceptance; this
    # is also what stops a headless-shaped record riding in on extras.
    for extra in ({"metadata": {"x": 1}}, {"transcript_sha": "a" * 64}, {"client ": "codex_desktop"}):
        with pytest.raises(RdPromptCanaryRefusal):
            validate_rd_prompt_canary_receipt({**receipt(), **extra}, now=RECEIPT_NOW)


def test_non_string_field_names_refused() -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt({**receipt(), 1: "x"}, now=RECEIPT_NOW)


def test_cyclic_structure_is_refused_without_recursion() -> None:
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    try:
        validate_rd_prompt_canary_receipt(receipt(metadata=cyclic), now=RECEIPT_NOW)
    except RdPromptCanaryRefusal:
        pass
    else:
        pytest.fail("cyclic metadata must be refused")


def test_duplicate_pass_receipt_same_prompt_window_is_refused() -> None:
    # A duplicate is exactly how a relabelled headless receipt hides,
    # so the pair raises instead of resolving first-wins.
    first = receipt()
    second = receipt(operator="muse-ogl-rd-2")
    with pytest.raises(RdPromptCanaryRefusal):
        is_rd_prompt_canary_satisfied([first, second], now=RECEIPT_NOW)


def test_touching_duplicate_windows_are_refused() -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        is_rd_prompt_canary_satisfied(
            [
                receipt(),
                receipt(started_at="2026-12-10T01:25:00Z", finished_at="2026-12-10T01:34:00Z"),
            ],
            now=RECEIPT_NOW,
        )


def test_disjoint_windows_for_same_prompt_are_allowed() -> None:
    assert is_rd_prompt_canary_satisfied(
        [
            receipt(),
            receipt(started_at="2026-12-09T01:00:00Z", finished_at="2026-12-09T01:25:00Z"),
        ],
        now=RECEIPT_NOW,
    )


def test_duplicate_fail_windows_do_not_block_a_pass() -> None:
    assert is_rd_prompt_canary_satisfied(
        [receipt(verdict="fail"), receipt(verdict="fail"), receipt()],
        now=RECEIPT_NOW,
    )


def test_naive_now_is_refused() -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        is_rd_prompt_canary_satisfied([receipt()], now=datetime(2026, 12, 10, 1, 35))


def test_recorded_fixture_exists_and_does_not_yet_satisfy() -> None:
    # No native Desktop run has been recorded yet; the fixture must exist
    # so the canary state is explicit, and it must not claim satisfaction.
    assert RECORDED_CANARY_PATH.is_file()
    assert load_rd_prompt_canary_receipts() == []
    assert not is_recorded_rd_prompt_canary_satisfied()


TRANSCRIPT_BYTES = b"native Codex Desktop /rd-prompt canary transcript\n"


def bound_receipt(**overrides: Any) -> dict[str, Any]:
    """A receipt whose digest is bound to the real transcript bytes."""
    bound: dict[str, Any] = {
        "evidence_path": TRANSCRIPT_EVIDENCE_PATH,
        "transcript_sha256": hashlib.sha256(TRANSCRIPT_BYTES).hexdigest(),
    }
    return receipt(**{**bound, **overrides})


def write_bound_fixture(tmp_path: Path, receipts: list[dict[str, Any]]) -> Path:
    transcript = tmp_path / TRANSCRIPT_EVIDENCE_PATH
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_bytes(TRANSCRIPT_BYTES)
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"receipts": receipts}), encoding="utf-8")
    return path


def test_recorded_receipt_with_matching_transcript_digest_satisfies(tmp_path: Path) -> None:
    # Spec section 4: the recorded receipt carries the sha256 of the saved
    # desktop transcript file; the recorded gate recomputes it from disk.
    path = write_bound_fixture(tmp_path, [bound_receipt()])
    assert is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path)


def test_forged_recorded_digest_is_recomputed_and_refused(tmp_path: Path) -> None:
    # Forged-record control: a stored "pass" plus a plausible digest cannot
    # satisfy when the evidence bytes hash to something else.
    forged = bound_receipt(transcript_sha256="a" * 64)
    path = write_bound_fixture(tmp_path, [forged])
    assert forged["verdict"] == "pass"
    assert not is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path)


def test_forged_padded_recorded_digest_never_satisfies(tmp_path: Path) -> None:
    # Forged-record control: padding the real transcript digest with
    # whitespace must not be strip-normalized into a satisfying record;
    # the recompute gate binds only the exact canonical digest string.
    real_digest = hashlib.sha256(TRANSCRIPT_BYTES).hexdigest()
    forged = bound_receipt(transcript_sha256=f" {real_digest} ")
    path = write_bound_fixture(tmp_path, [forged])
    assert forged["verdict"] == "pass"
    assert not is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path)


def test_recorded_receipt_with_missing_transcript_does_not_satisfy(tmp_path: Path) -> None:
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"receipts": [bound_receipt()]}), encoding="utf-8")
    assert not is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path)


@pytest.mark.parametrize("bad_root", ["tests", 42, True, float("nan"), 10**30])
def test_non_path_evidence_root_is_refused_typed(bad_root: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        is_recorded_rd_prompt_canary_satisfied(
            evidence_root=bad_root,  # type: ignore[arg-type]
            now=RECEIPT_NOW,
        )


def test_loader_reads_recorded_desktop_receipt(tmp_path: Path) -> None:
    bound = bound_receipt()
    path = write_bound_fixture(tmp_path, [bound])
    assert load_rd_prompt_canary_receipts(path) == [bound]
    assert is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path)


def test_recorded_headless_only_fixture_never_satisfies(tmp_path: Any) -> None:
    # Negative control from the acceptance checklist: a recorded fixture
    # holding only the RD#4969 headless shape must refuse to satisfy.
    headless = receipt(client="codex_cli", surface="headless_cli", transcript_sha256="b" * 64)
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"receipts": [headless]}), encoding="utf-8")
    assert load_rd_prompt_canary_receipts(path) == [headless]
    assert not is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW)


def test_recorded_duplicate_pass_fixture_fails_loudly(tmp_path: Path) -> None:
    bound = bound_receipt()
    path = write_bound_fixture(tmp_path, [bound, bound])
    with pytest.raises(RdPromptCanaryRefusal):
        is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path)


def test_future_dated_receipt_is_refused() -> None:
    future = receipt(recorded_at="2999-01-01T00:00:00Z")
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(future, now=RECEIPT_NOW)
    assert not is_rd_prompt_canary_satisfied([future], now=RECEIPT_NOW)

    before = datetime(2026, 12, 10, 1, 0, 0, tzinfo=UTC)
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(receipt(), now=before)
    at_receipt = datetime(2026, 12, 10, 1, 30, 0, tzinfo=UTC)
    assert validate_rd_prompt_canary_receipt(receipt(), now=at_receipt).issue_ref == 4975


def test_non_mapping_receipt_is_refused_and_skipped() -> None:
    for junk in ["codex_desktop", 4975, None, ["codex_desktop"]]:
        with pytest.raises(RdPromptCanaryRefusal):
            validate_rd_prompt_canary_receipt(junk)  # type: ignore[arg-type]
    assert not is_rd_prompt_canary_satisfied(["junk", 42, None], now=RECEIPT_NOW)  # type: ignore[arg-type]
    assert is_rd_prompt_canary_satisfied(["junk", receipt()], now=RECEIPT_NOW)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_path", ["/etc/passwd", "C:\\secret.json", "../outside.json", "tests/../../outside.json"])
def test_non_repo_relative_evidence_path_is_refused(bad_path: str) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(evidence_path=bad_path)


@pytest.mark.parametrize("bad_path", [None, 4975, True])
def test_non_string_evidence_path_is_refused(bad_path: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(evidence_path=bad_path)


def test_loader_missing_or_malformed_fails_closed(tmp_path: Any) -> None:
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


@pytest.mark.parametrize(
    "bad_path",
    ["C:transcript.txt", "C:/transcript.txt", "\\\\server\\share\\t.txt", "\\t.txt", "tests\\fixtures\\t.txt"],
)
def test_drive_or_rooted_evidence_path_is_refused(bad_path: str) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate(evidence_path=bad_path)


@pytest.mark.parametrize(
    "bad_now", [float("nan"), float("inf"), 10**30, True, "2026-12-10T01:35:00Z", date(2026, 12, 10)]
)
def test_non_datetime_now_is_refused_typed(bad_now: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(receipt(), now=bad_now)  # type: ignore[arg-type]
    with pytest.raises(RdPromptCanaryRefusal):
        is_rd_prompt_canary_satisfied([receipt()], now=bad_now)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_path", ["receipts.json", 42, True, float("nan"), 10**30])
def test_non_path_loader_argument_is_refused_typed(bad_path: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        load_rd_prompt_canary_receipts(bad_path)  # type: ignore[arg-type]
    assert not is_recorded_rd_prompt_canary_satisfied(bad_path, now=RECEIPT_NOW)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_receipts", [None, 42, True, "codex_desktop", b"codex_desktop"])
def test_non_iterable_receipts_container_is_refused_typed(bad_receipts: object) -> None:
    with pytest.raises(RdPromptCanaryRefusal):
        is_rd_prompt_canary_satisfied(bad_receipts, now=RECEIPT_NOW)  # type: ignore[arg-type]


def test_forged_pass_record_is_recomputed_and_refused() -> None:
    # The satisfier recomputes validity from the record itself; a stored
    # "pass" verdict cannot override a broken digest binding.
    forged = receipt(transcript_sha256="z" * 64)
    assert forged["verdict"] == "pass"
    assert not is_rd_prompt_canary_satisfied([forged], now=RECEIPT_NOW)


@pytest.mark.parametrize(
    "bad_start",
    ["0001-01-01T00:00:00Z", "1970-01-01T00:00:00Z", "1926-12-10T01:00:00Z"],
)
def test_run_window_start_outside_canary_window_is_refused(bad_start: str) -> None:
    # Spec section 1 bounds *both* window ends by the canary window. Bounding only
    # finished_at lets a receipt claim a run that began centuries ago and
    # "finished" yesterday, so the gate reports satisfied for a window no
    # desktop session could have produced.
    with pytest.raises(RdPromptCanaryRefusal):
        validate(started_at=bad_start)
    assert not is_rd_prompt_canary_satisfied([receipt(started_at=bad_start)], now=RECEIPT_NOW)


def test_run_window_start_just_inside_canary_window_is_accepted() -> None:
    start = RECEIPT_NOW - CANARY_WINDOW + timedelta(minutes=1)
    end = RECEIPT_NOW - timedelta(minutes=30)
    validated = validate(
        started_at=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        finished_at=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        recorded_at=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    assert validated.prompt_id == "rd-prompt"


def test_recorded_canary_fixture_window_is_self_consistent(tmp_path: Any) -> None:
    # The recorded fixture is the Section-4 human artifact; a lane that pastes
    # an absurd started_at must not flip the gate to satisfied.
    forged = receipt(started_at="1970-01-01T00:00:00Z")
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"receipts": [forged]}), encoding="utf-8")
    assert not is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW)


@pytest.mark.parametrize("extreme_now", [datetime.max.replace(tzinfo=UTC), datetime.min.replace(tzinfo=UTC)])
def test_extreme_aware_now_is_refused_typed(extreme_now: datetime) -> None:
    # Spec section 3: no OverflowError may escape the typed contract. The window
    # arithmetic (now +/- skew) overflows at the datetime bounds, so an
    # out-of-range now must surface as a refusal.
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(receipt(), now=extreme_now)
    with pytest.raises(RdPromptCanaryRefusal):
        is_rd_prompt_canary_satisfied([receipt()], now=extreme_now)


def test_loader_refuses_deeply_nested_json_without_recursion_error(tmp_path: Any) -> None:
    # Spec section 3: no RecursionError may escape. The in-memory cyclic
    # structure is refused by the closed schema, but a crafted fixture
    # file recurses inside the JSON parser itself, so the loader must
    # surface that as a typed refusal and the recorded gate must read
    # unsatisfied instead of crashing the caller.
    path = tmp_path / "deep.json"
    depth = 200_000
    path.write_text("[" * depth + "]" * depth, encoding="utf-8")
    with pytest.raises(RdPromptCanaryRefusal):
        load_rd_prompt_canary_receipts(path)
    assert not is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW)


def test_loader_refuses_deeply_nested_object_without_recursion_error(tmp_path: Any) -> None:
    # The nesting may also arrive inside the {"receipts": ...} shape,
    # where the value is never reached by the shape check because the
    # parse itself must fail closed.
    path = tmp_path / "deep_obj.json"
    depth = 200_000
    path.write_text('{"receipts": ' + "[" * depth + "]" * depth + "}", encoding="utf-8")
    with pytest.raises(RdPromptCanaryRefusal):
        load_rd_prompt_canary_receipts(path)
    assert not is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW)


@pytest.mark.parametrize("field", ["verdict", "issue_ref"])
def test_deeply_nested_field_value_is_refused_without_recursion_error(field: str) -> None:
    # Spec section 3: no RecursionError may escape. These two refusal
    # messages rendered the raw value, so a nested list past the repr
    # budget crashed instead of refusing — and because the satisfier
    # only traps RdPromptCanaryRefusal, the crash propagated past
    # is_rd_prompt_canary_satisfied too. A forged record must keep the
    # canary answering False, never crash its caller.
    deep: list = []
    for _ in range(30_000):
        deep = [deep]
    forged = receipt(**{field: deep})
    with pytest.raises(RdPromptCanaryRefusal):
        validate_rd_prompt_canary_receipt(forged, now=RECEIPT_NOW)
    assert not is_rd_prompt_canary_satisfied([forged], now=RECEIPT_NOW)


def test_recorded_receipt_recorded_before_its_run_does_not_satisfy(tmp_path: Path) -> None:
    # Gate-level control through the recorded fixture: even with a
    # digest-bound transcript, a receipt recorded long before its
    # claimed run finished must not flip the recorded gate.
    path = write_bound_fixture(tmp_path, [bound_receipt(recorded_at="2020-01-01T00:00:00Z")])
    assert not is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path)


REPO_ROOT = Path(__file__).resolve().parents[1]

# Any file already sitting in the repository whose bytes a lane can hash
# without ever running the desktop canary.
NON_TRANSCRIPT_PATHS = [
    "README.md",
    "SPEC.md",
    "backend/rd_prompt_canary.py",
    "tests/fixtures/rd_prompt_canary_4975.json",
]


@pytest.mark.parametrize(
    "evidence",
    NON_TRANSCRIPT_PATHS + ["docs/rd_prompt_canary_4975_notes.md", "tests/fixtures/session_context_notes.md"],
)
def test_evidence_path_must_name_a_canary_transcript(evidence: str) -> None:
    # Spec section 1 defines evidence_path as the path to the *transcript*
    # file, so a path that cannot hold the #4975 desktop transcript is a
    # schema violation, not merely a missing-evidence condition: the file
    # must sit beside the receipt document and carry the issue ref.
    with pytest.raises(RdPromptCanaryRefusal):
        validate(evidence_path=evidence)


@pytest.mark.parametrize("evidence", NON_TRANSCRIPT_PATHS)
def test_recorded_digest_of_an_existing_repo_file_does_not_satisfy(tmp_path: Path, evidence: str) -> None:
    # Forged-record control: the digest binding must pin a desktop
    # transcript, not any committed file. Before this rule the recorded
    # gate returned True for sha256(README.md), so a lane could report the
    # native Desktop canary satisfied with no transcript at all.
    digest = hashlib.sha256((REPO_ROOT / evidence).read_bytes()).hexdigest()
    forged = receipt(evidence_path=evidence, transcript_sha256=digest)
    assert (REPO_ROOT / evidence).is_file()
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"receipts": [forged]}), encoding="utf-8")
    assert is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=REPO_ROOT) is False


def test_recorded_empty_transcript_does_not_satisfy(tmp_path: Path) -> None:
    # The digest of zero bytes is public knowledge, so a committed
    # empty "transcript" proves nothing about a desktop run.
    transcript = tmp_path / TRANSCRIPT_EVIDENCE_PATH
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_bytes(b"")
    forged = bound_receipt(transcript_sha256=hashlib.sha256(b"").hexdigest())
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"receipts": [forged]}), encoding="utf-8")
    assert is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path) is False


def test_canary_transcript_path_convention_is_accepted() -> None:
    # Positive control: the section 4 human artifact path stays valid, so
    # the transcript rule cannot over-reject the real capture.
    validated = validate(evidence_path=TRANSCRIPT_EVIDENCE_PATH)
    assert validated.evidence_path == TRANSCRIPT_EVIDENCE_PATH


@pytest.mark.parametrize(
    "evidence",
    [
        "tests/fixtures//rd_prompt_canary_4975_transcript.txt",
        "tests/./fixtures/rd_prompt_canary_4975_transcript.txt",
        "tests/fixtures/rd_prompt_canary_4975_transcript.TXT",
        "tests/fixtures/rd_prompt_canary_4975_.txt",
    ],
)
def test_noncanonical_evidence_path_is_refused(evidence: str) -> None:
    # The closed schema is canonical (lowercase hex digests, unpadded text):
    # a transcript path that only names the artifact after normalization —
    # doubled or dot segments, an uppercase suffix, or an empty run id —
    # is a different claim than the section 4 capture path, so it refuses
    # instead of being quietly normalized onto the real transcript.
    with pytest.raises(RdPromptCanaryRefusal):
        validate(evidence_path=evidence)
    assert not is_rd_prompt_canary_satisfied([receipt(evidence_path=evidence)], now=RECEIPT_NOW)


def test_forged_noncanonical_evidence_path_never_satisfies_recorded_gate(tmp_path: Path) -> None:
    # Forged-record control: the digest matches the real transcript bytes,
    # but the recorded claim reaches them through a non-canonical alias.
    # The recorded gate recomputes the digest, yet must still refuse,
    # because the alias is not the canonical section 4 artifact path.
    forged = bound_receipt(evidence_path="tests/fixtures//rd_prompt_canary_4975_transcript.txt")
    path = write_bound_fixture(tmp_path, [forged])
    assert is_recorded_rd_prompt_canary_satisfied(path, now=RECEIPT_NOW, evidence_root=tmp_path) is False
