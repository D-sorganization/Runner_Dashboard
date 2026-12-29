"""A scheduled scan needs explicit, consistent completion evidence (#5398)."""

from __future__ import annotations

import json
from collections.abc import Mapping

import pytest

from scripts import check_merge_shepherd_24h as checker

_REPO = checker.UPSTREAMDRIFT
_OTHER = "example/other"


def _workflow_log(payload: Mapping[str, object]) -> str:
    prefix = "shepherd\tMerge shepherd pass\t2026-12-26T07:16:59.3211915Z "
    return "\n".join(prefix + line for line in json.dumps(payload, indent=2).splitlines())


def _log(kind: str, *values: object) -> str:
    rows = [{"repo": _REPO, "scan_complete": value} for value in values]
    rows.append({"repo": _OTHER, "scan_complete": True})
    payload = json.dumps({"scan_ledger": rows}, indent=2)
    if kind == "json":
        return payload
    if kind == "fenced":
        return f"workflow output\n```json\n{payload}\n```"
    if kind == "summary":
        return "\n".join(
            f"| {row['repo']} | scanned | time | {json.dumps(row['scan_complete'])} | time | |" for row in rows
        )
    if kind == "reverse":
        rows = [dict(reversed(row.items())) for row in rows]
    return _workflow_log({"scan_ledger": rows})


@pytest.mark.parametrize("kind", ["json", "fenced", "prefixed", "reverse", "summary"])
@pytest.mark.parametrize("value", ["false", "true", 1, None, False, True])
def test_only_explicit_consistent_completion_passes(kind: str, value: object) -> None:
    ledger = checker.parse_scan_ledger(_log(kind, value, True))
    assert ledger == {_REPO: value is True, _OTHER: True}
    run = checker.RunAssessment(1, "2026-12-24T00:00:00Z", ledger)
    assert checker.evaluate_runs([run]).ok is (value is True)


@pytest.mark.parametrize("kind", ["json", "fenced"])
@pytest.mark.parametrize("value", ["false", "true", 1, 1.0, ["true"], {"complete": True}])
def test_truthy_json_is_not_a_completed_scan(kind: str, value: object) -> None:
    assert checker.parse_scan_ledger(_log(kind, value))[_REPO] is False


def test_another_fenced_block_cannot_hide_a_partial_scan() -> None:
    log = _log("fenced", True) + "\n" + _log("fenced", False)
    assert checker.parse_scan_ledger(log) == {_REPO: False, _OTHER: True}


@pytest.mark.parametrize("kind", ["prefixed", "reverse"])
def test_truncated_boolean_prefix_is_not_evidence(kind: str) -> None:
    log = _log(kind, True).replace("true", "trueish", 1)
    assert checker.parse_scan_ledger(log).get(_REPO) is not True


def test_unrelated_table_cannot_override_workflow_ledger() -> None:
    log = _log("prefixed", True) + f"\n| {_REPO} | running | time | pending |"
    assert checker.parse_scan_ledger(log)[_REPO] is True


def test_unrelated_json_row_outside_scan_ledger_does_not_certify_coverage() -> None:
    payload = {"results": [{"repo": _REPO, "scan_complete": True}], "scan_ledger": []}
    assert checker.parse_scan_ledger(json.dumps(payload)) == {}


def test_workflow_result_outside_empty_ledger_is_not_evidence() -> None:
    payload = {"results": [{"repo": _REPO, "scan_complete": True}], "scan_ledger": []}
    assert checker.parse_scan_ledger(_workflow_log(payload)) == {}


def test_missing_workflow_flag_cannot_be_hidden_by_a_later_success() -> None:
    rows = [{"repo": _REPO}, {"repo": _REPO, "scan_complete": True}]
    assert checker.parse_scan_ledger(_workflow_log({"scan_ledger": rows})) == {_REPO: False}


def test_workflow_scan_evidence_cannot_cross_nested_object_boundaries() -> None:
    rows = [{"repo": _REPO, "detail": {"scan_complete": True}, "scan_complete": False}]
    assert checker.parse_scan_ledger(_workflow_log({"scan_ledger": rows})) == {_REPO: False}


def test_damaged_workflow_ledger_does_not_fall_back_to_unrelated_table() -> None:
    damaged = _log("prefixed", False).replace("false", "falseish", 1)
    assert checker.parse_scan_ledger(damaged + "\n" + _log("summary", True)).get(_REPO) is not True


@pytest.mark.parametrize(
    "fields",
    [
        '"scan_complete": false, "scan_complete": true',
        '"outcome": "fetch_error", "outcome": "scanned", "scan_complete": true',
        r'"scan_complete": "false", "scan_\u0063omplete": true',
        '"repo": "example/other", "scan_complete": true',
    ],
)
def test_duplicate_row_fields_cannot_certify_a_scan(fields: str) -> None:
    log = '{"scan_ledger": [{' + fields + ', "repo": "' + _REPO + '"}]}'
    assert checker.parse_scan_ledger(log).get(_REPO) is not True


def test_duplicate_ledger_key_cannot_mask_a_partial_scan() -> None:
    log = _log("json", False)[:-1] + "," + _log("json", True)[1:]
    assert checker.parse_scan_ledger(log).get(_REPO) is not True


@pytest.mark.parametrize("damaged_first", [True, False])
def test_truncated_report_cannot_be_ignored_beside_complete_report(damaged_first: bool) -> None:
    damaged = _log("prefixed", False).rsplit("\n", 1)[0]
    complete = _log("prefixed", True)
    reports = [damaged, complete] if damaged_first else [complete, damaged]
    assert checker.parse_scan_ledger("\n".join(reports)).get(_REPO) is not True


def test_unrelated_damaged_log_line_does_not_invalidate_scan() -> None:
    log = "{unrelated output\n" + _log("prefixed", True) + "\n{trailing output"
    assert checker.parse_scan_ledger(log) == {_REPO: True, _OTHER: True}


def test_misshapen_partial_ledger_cannot_be_hidden_by_a_complete_report() -> None:
    damaged = _workflow_log({"scan_ledger": {"repo": _REPO, "scan_complete": False}})
    assert checker.parse_scan_ledger(damaged + "\n" + _log("prefixed", True)).get(_REPO) is not True


_SUMMARY_ROW = f"| {_REPO} | scanned | time | true | time | |"
_QUEUE_TABLE = (
    "| repo | outcome | scanned_at | queued | last_complete_pass_utc | reason |\n"
    "| --- | --- | --- | --- | --- | --- |\n" + _SUMMARY_ROW
)


@pytest.mark.parametrize(
    "log",
    [
        f"| {_REPO} | main | abc | true |",
        _SUMMARY_ROW.split("true")[0] + "true |",
        json.dumps({"message": _SUMMARY_ROW}),
        f"debug: {_SUMMARY_ROW}",
        _QUEUE_TABLE,
        _SUMMARY_ROW.replace("scanned", "fetch_error"),
        _SUMMARY_ROW.replace("scanned", "queued"),
        _SUMMARY_ROW + " extra |",
    ],
)
def test_non_scan_rows_cannot_certify_coverage(log: str) -> None:
    ledger = checker.parse_scan_ledger(log)
    run = checker.RunAssessment(1, "2026-12-26T00:00:00Z", ledger)
    assert not checker.evaluate_runs([run]).ok


def test_summary_fallback_respects_table_boundaries_and_workflow_prefixes() -> None:
    from scripts.merge_shepherd_pass import _step_summary_markdown

    rows = [
        {"repo": _OTHER, "outcome": "retried_ok", "scanned_at": "time", "scan_complete": True, "reason": "a | b"},
        {
            "repo": "org/error",
            "outcome": "fetch_error",
            "scanned_at": "time",
            "scan_complete": False,
            "reason": "a | b",
        },
    ]
    summary = _step_summary_markdown({"scan_ledger": rows}).split("```json")[0]
    prefix = "shepherd\tMerge shepherd pass\t2026-12-26T07:16:59.3211915Z "
    log = "\n".join(prefix + line for line in (summary + "\n" + _QUEUE_TABLE).splitlines())
    assert checker.parse_scan_ledger(log) == {_OTHER: True, "org/error": False}


@pytest.mark.parametrize(
    "outcome",
    ["fetch_error", "unreadable_access", "scan_budget_exhausted", "unknown", None, True, [], {}],
)
def test_contradictory_json_outcome_cannot_certify_a_scan(outcome: object) -> None:
    rows = [
        {"repo": _REPO, "outcome": outcome, "scan_complete": True},
        {"repo": _REPO, "outcome": "retried_ok", "scan_complete": True},
    ]
    ledger = checker.parse_scan_ledger(_workflow_log({"scan_ledger": rows}))
    assert ledger == {_REPO: False}
    assert not checker.evaluate_runs([checker.RunAssessment(1, "time", ledger)]).ok


@pytest.mark.parametrize("outcome", ["scanned", "retried_ok"])
@pytest.mark.parametrize("complete", [False, True])
def test_successful_json_outcome_still_requires_true(outcome: str, complete: bool) -> None:
    row = {"repo": _REPO, "outcome": outcome, "scan_complete": complete}
    assert checker.parse_scan_ledger(_workflow_log({"scan_ledger": [row]})) == {_REPO: complete}


def test_conflicting_outcome_counts_toward_partial_streak() -> None:
    rows = [
        {"repo": _REPO, "scan_complete": True},
        {"repo": _OTHER, "outcome": "fetch_error", "scan_complete": True},
    ]
    ledger = checker.parse_scan_ledger(_workflow_log({"scan_ledger": rows}))
    runs = [checker.RunAssessment(i, "time", ledger) for i in (1, 2)]
    assert checker.evaluate_runs(runs[:1]).ok
    assert any(f"repeated partial coverage: {_OTHER}" in msg for msg in checker.evaluate_runs(runs).failures)
