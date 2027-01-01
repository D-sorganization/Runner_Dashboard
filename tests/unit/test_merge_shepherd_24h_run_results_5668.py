"""RD #5668: the 24h checker judges workflow run results, not only scan coverage.

Replay: runs went red (arm guard refused #6454) while every repo scan was complete.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from scripts import check_merge_shepherd_24h as checker

_START = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
_NOW = _START + timedelta(hours=23)
_BAD = 13
_STALE = '{"guard": "run_age_clock", "status": "queue_stale"}'
_ZERO_JOBS = '{"total_count": 0, "jobs": []}'
_LEDGER = {"scan_ledger": [{"repo": checker.UPSTREAMDRIFT, "outcome": "scanned", "scan_complete": True}]}
_COMPLETE = "```json\n" + json.dumps(_LEDGER) + "\n```"


def _row(i: int, **over: object) -> dict[str, object]:
    stamp = (_START + timedelta(hours=i - 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row: dict[str, object] = {"databaseId": i, "createdAt": stamp, "status": "completed",
                              "conclusion": "success", "event": "schedule"}
    return {**row, **over}


def _rows(bad: dict[int, dict[str, object]] | None = None) -> list[dict[str, object]]:
    bad = bad or {}
    return [_row(i, **bad.get(i, {})) for i in range(24, 0, -1)]


def _assess(
    rows: list[object], *, logs: dict[int, str] | None = None, fetches: list[int] | None = None
) -> checker.WindowAssessment:
    logs = logs or {}
    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["run", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows))
        if cmd[1:3] == ["run", "view"]:
            if fetches is not None:
                fetches.append(int(cmd[3]))
            return subprocess.CompletedProcess(cmd, 0, logs.get(int(cmd[3]), _COMPLETE))
        assert cmd[1] == "api"
        return subprocess.CompletedProcess(cmd, 0, _ZERO_JOBS)

    return checker.assess_window(repo="org/project", runner=run, now=_NOW)


def test_failed_run_conclusion_fails_even_when_every_scan_is_complete() -> None:
    verdict = checker.evaluate_runs(_assess(_rows({_BAD: {"conclusion": "failure"}})).assessments)
    assert not verdict.ok
    assert any(f"run {_BAD}: workflow conclusion=failure" in line and "#5668" in line for line in verdict.failures)
    assert not any("scan_complete" in line for line in verdict.failures)


def test_all_success_conclusions_and_complete_scans_pass() -> None:
    window = _assess(_rows())
    assert window.defects == () and checker.evaluate_runs(window.assessments).ok is True


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure", "cancelled", "action_required"])
def test_any_non_success_terminal_conclusion_is_a_failure(conclusion: str) -> None:
    verdict = checker.evaluate_runs(_assess(_rows({_BAD: {"conclusion": conclusion}})).assessments)
    assert any(f"run {_BAD}: workflow conclusion={conclusion}" in line for line in verdict.failures)


def test_refusal_and_jobless_cancellation_keep_their_own_state_without_a_duplicate_line() -> None:
    window = _assess([_row(1, conclusion="failure"), _row(2, conclusion="cancelled")], logs={1: _STALE, 2: ""})
    failures = checker.evaluate_runs(window.assessments).failures
    assert any("run 1: refused before scanning (queue_stale)" in line for line in failures)
    assert any("run 2: cancelled before starting" in line for line in failures)
    assert not any("workflow conclusion=" in line for line in failures)


@pytest.mark.parametrize("conclusion", [..., None, "", " success", "SUCCESS", "weird", 7])
def test_missing_or_invalid_conclusion_is_a_metadata_defect(conclusion: object) -> None:
    rows = _rows()
    index = 24 - _BAD
    if conclusion is ...:
        rows[index].pop("conclusion")
    else:
        rows[index]["conclusion"] = conclusion
    fetches: list[int] = []
    window = _assess(rows, fetches=fetches)
    assert window.assessments == [] and fetches == []
    assert any(f"scheduled run {_BAD}" in line and "conclusion" in line and "#5668" in line for line in window.defects)


def test_main_fails_and_reports_the_failed_run_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(checker, "_list_scheduled_runs", lambda **kw: _rows({_BAD: {"conclusion": "failure"}}))
    monkeypatch.setattr(checker, "_fetch_run_log", lambda run_id, **kw: _COMPLETE)
    assert checker.main(["--now", _NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), "--cadence-minutes", "60"]) == 1
    report = json.loads(capsys.readouterr().out)
    by_id = {item["run_id"]: item for item in report["runs"]}
    assert by_id[_BAD]["conclusion"] == "failure"
    assert any(f"run {_BAD}: workflow conclusion=failure" in line for line in report["failures"])
