"""Distinguish unavailable/empty shepherd logs from missing scan rows (#5447).

The 24h checker must keep failing all three outcomes, but a failed log fetch
and a blank log each need their own diagnostic tied to the run ID, exposed in
the per-run JSON, while the remaining ticks are still evaluated. Partial
stdout from a failed read is never accepted and arbitrary CLI output is
never echoed into the report.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import check_merge_shepherd_24h as checker

_MARKER = "ARBITRARY-CLI-OUTPUT"
_COMPLETE = json.dumps({"scan_ledger": [{"repo": checker.UPSTREAMDRIFT, "outcome": "scanned", "scan_complete": True}]})
_OTHER_ONLY = json.dumps(
    {"scan_ledger": [{"repo": "D-sorganization/AffineDrift", "outcome": "scanned", "scan_complete": True}]}
)
_ZERO_JOBS = '{"total_count": 0, "jobs": []}'


def _assess(
    ticks: list[tuple[str, int, str]],
    *,
    timeout_ids: set[int] | None = None,
) -> checker.WindowAssessment:
    """Assess a window through the real reader with a fake ``gh`` runner.

    ``ticks`` is ``(conclusion, log_exit, log_stdout)`` oldest first; run ids
    are 1-based in that order. The jobs endpoint always verifies zero jobs.
    """
    timeout_ids = timeout_ids or set()
    start = datetime(2026, 12, 25, 16, tzinfo=UTC)
    rows = [
        {
            "databaseId": i,
            "event": "schedule",
            "createdAt": (start + timedelta(minutes=20 * i)).isoformat(),
            "status": "completed",
            "conclusion": conclusion,
        }
        for i, (conclusion, _, _) in enumerate(ticks, 1)
    ]

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["run", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows[::-1]))
        if cmd[1:3] == ["run", "view"]:
            run_id = int(cmd[3])
            if run_id in timeout_ids:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=120)
            _, exit_code, stdout = ticks[run_id - 1]
            return subprocess.CompletedProcess(cmd, exit_code, stdout)
        assert cmd[1] == "api"
        return subprocess.CompletedProcess(cmd, 0, _ZERO_JOBS)

    return checker.assess_window(repo="org/project", runner=run, now=datetime(2026, 12, 25, 20, tzinfo=UTC))


def test_failed_log_fetch_is_unavailable_and_partial_stdout_is_never_accepted() -> None:
    window = _assess([("failure", 1, _COMPLETE + _MARKER), ("success", 0, _COMPLETE)])
    failed, healthy = window.assessments
    assert failed.log_diagnostic == checker.LOG_UNAVAILABLE
    assert failed.scan_complete == {}  # partial stdout from a failed read proves nothing
    assert healthy.log_diagnostic == ""
    assert healthy.scan_complete[checker.UPSTREAMDRIFT] is True  # other ticks still evaluated

    failures = checker.evaluate_runs(window.assessments).failures
    assert any("run 1" in line and checker.LOG_UNAVAILABLE in line for line in failures)
    assert not any("run 2" in line for line in failures)
    assert not any(_MARKER in line for line in failures)


@pytest.mark.parametrize("blank", ["", " \n\t\n"])
def test_blank_log_is_empty_not_unavailable(blank: str) -> None:
    window = _assess([("success", 0, blank)])
    (run,) = window.assessments
    assert run.log_diagnostic == checker.LOG_EMPTY
    failures = checker.evaluate_runs([run]).failures
    assert any("run 1" in line and checker.LOG_EMPTY in line for line in failures)
    assert not any(checker.LOG_UNAVAILABLE in line for line in failures)


def test_readable_report_missing_the_row_keeps_the_missing_diagnostic() -> None:
    window = _assess([("success", 0, _OTHER_ONLY)])
    (run,) = window.assessments
    assert run.log_diagnostic == ""
    failures = checker.evaluate_runs([run]).failures
    assert any("run 1: UpstreamDrift scan_complete missing from log" in line for line in failures)
    assert not any(checker.LOG_UNAVAILABLE in line or checker.LOG_EMPTY in line for line in failures)


def test_timed_out_log_fetch_is_unavailable_for_that_run_only() -> None:
    window = _assess([("failure", 0, ""), ("success", 0, _COMPLETE)], timeout_ids={1})
    verdict = checker.evaluate_runs(window.assessments)
    assert not verdict.ok
    assert window.assessments[0].log_diagnostic == checker.LOG_UNAVAILABLE
    assert window.assessments[1].scan_complete[checker.UPSTREAMDRIFT] is True
    assert any("run 1" in line and checker.LOG_UNAVAILABLE in line for line in verdict.failures)


@pytest.mark.requires_posix
@pytest.mark.parametrize(
    ("exit_code", "raw_log"),
    [
        pytest.param(0, _COMPLETE.encode() + b"\xff" + _MARKER.encode(), id="invalid-byte"),
        pytest.param(1, _MARKER.encode() + "\u2713".encode()[:2], id="partial-stdout-cut-mid-character"),
    ],
)
def test_undecodable_log_is_unavailable_for_that_run_only(
    exit_code: int,
    raw_log: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A real ``gh`` child, because ``subprocess.run`` itself raises ``UnicodeDecodeError``."""
    rows = [
        {
            "databaseId": run_id,
            "event": "schedule",
            "createdAt": f"2026-12-18T00:{20 * (run_id - 1):02d}:00Z",
            "status": "completed",
            "conclusion": "success",
        }
        for run_id in (3, 2, 1)
    ]
    logs = {"1": (0, _COMPLETE.encode()), "2": (exit_code, raw_log), "3": (0, _COMPLETE.encode())}
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"exit_code, stdout = (0, {json.dumps(rows).encode()!r})\n"
        "if sys.argv[1:3] == ['run', 'view']:\n"
        f"    exit_code, stdout = {logs!r}[sys.argv[3]]\n"
        "sys.stdout.buffer.write(stdout)\n"
        "sys.exit(exit_code)\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    monkeypatch.setenv("MERGE_SHEPHERD_GH", str(fake_gh))

    assert checker.main(["--now", "2026-12-18T00:40:00Z", "--hours", "1.25", "--cadence-minutes", "20"]) == 1
    out = capsys.readouterr().out
    report = json.loads(out)
    (failure,) = report["failures"]  # the undecodable log is the only defect reported
    assert failure.startswith("run 2: ") and checker.LOG_UNAVAILABLE in failure
    by_id = {item["run_id"]: item for item in report["runs"]}
    assert {run_id: item["log_diagnostic"] for run_id, item in by_id.items()} == {
        1: "",
        2: checker.LOG_UNAVAILABLE,
        3: "",
    }
    assert {run_id: item["upstream_complete"] for run_id, item in by_id.items()} == {1: True, 2: None, 3: True}
    assert _MARKER not in out


def test_verified_zero_job_cancellation_survives_an_unavailable_log() -> None:
    window = _assess([("cancelled", 1, _MARKER)])
    (run,) = window.assessments
    assert run.cancelled_before_start is True
    failures = checker.evaluate_runs([run]).failures
    assert any("cancelled before starting" in line for line in failures)
    assert not any(_MARKER in line for line in failures)


def test_main_exposes_log_diagnostic_in_per_run_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        {"databaseId": 7, "createdAt": "2026-12-18T00:00:00Z", "status": "completed", "event": "schedule"},
        {"databaseId": 8, "createdAt": "2026-12-18T00:20:00Z", "status": "completed", "event": "schedule"},
    ]
    monkeypatch.setattr(checker, "_list_scheduled_runs", lambda **kw: rows)
    monkeypatch.setattr(
        checker,
        "_fetch_run_log",
        lambda run_id, **kw: (_ for _ in ()).throw(OSError("boom")) if run_id == 7 else _COMPLETE,
    )
    assert checker.main(["--now", "2026-12-18T00:20:00Z", "--hours", "1.25", "--cadence-minutes", "20"]) == 1
    out = capsys.readouterr().out
    report = json.loads(out)
    by_id = {item["run_id"]: item for item in report["runs"]}
    assert by_id[7]["log_diagnostic"] == checker.LOG_UNAVAILABLE
    assert by_id[8]["log_diagnostic"] == ""
    assert _MARKER not in out and "boom" not in out


@pytest.mark.parametrize("bad", [True, 1, 1.5, float("nan"), float("inf"), None, "missing_row", "LOG_EMPTY"])
def test_run_assessment_rejects_invalid_log_diagnostic(bad: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        checker.RunAssessment(run_id=1, created_at="2026-12-18T00:00:00Z", log_diagnostic=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [True, 1, 1.5, float("nan"), float("inf"), None, "log_unavailable"])
def test_run_assessment_rejects_invalid_log_error(bad: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        checker.RunAssessment(run_id=1, created_at="2026-12-18T00:00:00Z", log_error=bad)  # type: ignore[arg-type]


def test_run_assessment_keeps_log_diagnostic_and_log_error_in_sync() -> None:
    by_diagnostic = checker.RunAssessment(run_id=1, created_at="2026-12-18T00:00:00Z", log_diagnostic=checker.LOG_EMPTY)
    assert by_diagnostic.log_error == checker.LOG_ERROR_EMPTY
    by_error = checker.RunAssessment(run_id=1, created_at="2026-12-18T00:00:00Z", log_error="unavailable")
    assert by_error.log_diagnostic == checker.LOG_UNAVAILABLE
    with pytest.raises(ValueError, match="same log outcome"):
        checker.RunAssessment(
            run_id=1,
            created_at="2026-12-18T00:00:00Z",
            log_diagnostic=checker.LOG_EMPTY,
            log_error="unavailable",
        )
