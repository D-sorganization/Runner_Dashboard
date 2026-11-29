"""Unit tests for the opt-in merge-queue shadow advisory (#4684).

The advisory shadows the ``hold-label-gate`` check from ``ci-standard.yml``:
it predicts, before CI runs, whether the check will pass or fail purely from
the PR's labels, and records the timestamped prediction to a silent
append-only JSONL file keyed by ``(repo, merge_group_sha, check, attempt)``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts import pre_pr
from scripts.queue_advisory import (
    ADVISORY_CHECK,
    REASON_HOLD_LABEL,
    REASON_NO_HOLD_LABEL,
    REASON_UNAVAILABLE,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_UNKNOWN,
    Prediction,
    Record,
    append_record,
    fetch_pr_labels,
    load_records,
    main,
    predict,
    record_advisory,
    render_summary,
    summarize_records,
)


@dataclass
class FakeProcess:
    """Minimal stand-in for subprocess.CompletedProcess[str]."""

    returncode: int
    stdout: str
    stderr: str


def _record(
    attempt: int,
    prediction: str = VERDICT_PASS,
    reason_code: str = REASON_NO_HOLD_LABEL,
    sha: str = "abc",
    check: str = ADVISORY_CHECK,
) -> Record:
    return Record(
        timestamp="2026-11-29T00:00:00+00:00",
        repo="owner/repo",
        merge_group_sha=sha,
        check=check,
        attempt=attempt,
        prediction=prediction,
        reason_code=reason_code,
        elapsed_s=0.1,
    )


# --- predict(): the pure decision the advisory shadows ----------------------


def test_predict_fails_on_blocking_hold_label() -> None:
    prediction = predict(["do-not-merge"])
    assert prediction.verdict == VERDICT_FAIL
    assert prediction.reason_code == REASON_HOLD_LABEL


def test_predict_is_case_insensitive_and_trimmed() -> None:
    prediction = predict(["  NEEDS-OWNER "])
    assert prediction.verdict == VERDICT_FAIL
    assert prediction.reason_code == REASON_HOLD_LABEL


def test_predict_passes_without_blocking_label() -> None:
    prediction = predict(["spec-exempt", "agent:deepseek"])
    assert prediction.verdict == VERDICT_PASS
    assert prediction.reason_code == REASON_NO_HOLD_LABEL


# --- fetch_pr_labels(): gh wrapper, fail-closed -----------------------------


def test_fetch_pr_labels_returns_none_when_no_pr() -> None:
    def fake_run(command, **kwargs):
        return FakeProcess(1, "", "no pull requests found for branch")

    assert fetch_pr_labels(run=fake_run) is None


def test_fetch_pr_labels_parses_json_array() -> None:
    seen: list[list[str]] = []

    def fake_run(command, **kwargs):
        seen.append(command)
        return FakeProcess(0, '["do-not-merge", "hold"]', "")

    assert fetch_pr_labels("owner/repo", run=fake_run) == ["do-not-merge", "hold"]
    assert "--repo" in seen[0] and "owner/repo" in seen[0]


def test_fetch_pr_labels_rejects_non_list_payload() -> None:
    def fake_run(command, **kwargs):
        return FakeProcess(0, '{"labels": []}', "")

    with pytest.raises(RuntimeError):
        fetch_pr_labels(run=fake_run)


# --- append_record() / load_records() / next_attempt() ----------------------


def test_append_record_increments_attempt_per_key(tmp_path: Path) -> None:
    path = tmp_path / "advisory.jsonl"
    stamps = iter(
        ["2026-11-29T00:00:00+00:00", "2026-11-29T00:01:00+00:00", "2026-11-29T00:02:00+00:00"]
    )

    def now() -> str:
        return next(stamps)

    first = append_record(
        path, "owner/repo", "abc", ADVISORY_CHECK,
        Prediction(VERDICT_PASS, REASON_NO_HOLD_LABEL), 0.1, now=now,
    )
    second = append_record(
        path, "owner/repo", "abc", ADVISORY_CHECK,
        Prediction(VERDICT_FAIL, REASON_HOLD_LABEL), 0.2, now=now,
    )
    third = append_record(
        path, "owner/repo", "def", ADVISORY_CHECK,
        Prediction(VERDICT_PASS, REASON_NO_HOLD_LABEL), 0.3, now=now,
    )

    assert (first.attempt, second.attempt, third.attempt) == (1, 2, 1)
    records = load_records(path)
    assert [r.timestamp for r in records] == [
        "2026-11-29T00:00:00+00:00",
        "2026-11-29T00:01:00+00:00",
        "2026-11-29T00:02:00+00:00",
    ]


def test_append_record_writes_one_json_line_per_record(tmp_path: Path) -> None:
    path = tmp_path / "advisory.jsonl"
    append_record(
        path, "owner/repo", "abc", ADVISORY_CHECK,
        Prediction(VERDICT_PASS, REASON_NO_HOLD_LABEL), 0.1,
        now=lambda: "2026-11-29T00:00:00+00:00",
    )
    append_record(
        path, "owner/repo", "abc", ADVISORY_CHECK,
        Prediction(VERDICT_FAIL, REASON_HOLD_LABEL), 0.2,
        now=lambda: "2026-11-29T00:00:00+00:00",
    )

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    for line in lines:
        data = json.loads(line)
        assert data["check"] == ADVISORY_CHECK
        assert data["repo"] == "owner/repo"


def test_load_records_handles_missing_and_empty_file(tmp_path: Path) -> None:
    assert load_records(tmp_path / "does-not-exist.jsonl") == []
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert load_records(empty) == []


# --- record_advisory(): orchestration with injectable fetcher ---------------


def test_record_advisory_unknown_when_fetch_returns_none(tmp_path: Path) -> None:
    record = record_advisory("owner/repo", "abc", lambda: None, path=tmp_path / "a.jsonl", clock=lambda: 0.0)
    assert record.prediction == VERDICT_UNKNOWN
    assert record.reason_code == REASON_UNAVAILABLE


def test_record_advisory_unknown_when_fetch_raises(tmp_path: Path) -> None:
    def boom():
        raise RuntimeError("gh offline")

    record = record_advisory("owner/repo", "abc", boom, path=tmp_path / "a.jsonl", clock=lambda: 0.0)
    assert record.prediction == VERDICT_UNKNOWN
    assert record.reason_code == REASON_UNAVAILABLE


def test_record_advisory_predicts_from_labels_and_measures_elapsed(tmp_path: Path) -> None:
    ticks = iter([10.0, 12.5])
    record = record_advisory(
        "owner/repo", "abc", lambda: ["do-not-merge"],
        path=tmp_path / "a.jsonl", clock=lambda: next(ticks),
    )
    assert record.prediction == VERDICT_FAIL
    assert record.reason_code == REASON_HOLD_LABEL
    assert record.elapsed_s == 2.5


# --- summarize_records() / render_summary() ---------------------------------


def test_summarize_counts_only_checked_records() -> None:
    records = [
        _record(1),
        _record(2),
        _record(3, prediction=VERDICT_FAIL, reason_code=REASON_HOLD_LABEL),
        _record(4, prediction=VERDICT_UNKNOWN, reason_code=REASON_UNAVAILABLE),
        _record(1, check="other-check"),
    ]
    summary = summarize_records(records, ADVISORY_CHECK)
    assert summary.total == 4
    assert summary.verdicts == {VERDICT_PASS: 2, VERDICT_FAIL: 1, VERDICT_UNKNOWN: 1}
    assert summary.reason_codes == {
        REASON_NO_HOLD_LABEL: 2,
        REASON_HOLD_LABEL: 1,
        REASON_UNAVAILABLE: 1,
    }


def test_render_summary_lists_verdict_counts() -> None:
    summary = summarize_records(
        [_record(1), _record(2), _record(3, prediction=VERDICT_FAIL, reason_code=REASON_HOLD_LABEL)], ADVISORY_CHECK
    )
    text = render_summary(summary)
    assert "pass: 2" in text
    assert "fail: 1" in text
    assert "unknown: 0" in text


# --- CLI summary path -------------------------------------------------------


def test_main_summary_reads_records_and_prints_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "advisory.jsonl"
    append_record(
        path, "owner/repo", "abc", ADVISORY_CHECK,
        Prediction(VERDICT_PASS, REASON_NO_HOLD_LABEL), 0.1,
        now=lambda: "2026-11-29T00:00:00+00:00",
    )
    assert main(["--record", str(path), "--summary"]) == 0
    captured = capsys.readouterr().out
    assert "pass: 1" in captured


def test_main_summary_on_empty_file_is_safe(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "advisory.jsonl"
    path.write_text("", encoding="utf-8")
    assert main(["--record", str(path), "--summary"]) == 0
    assert "0 record(s)" in capsys.readouterr().out


# --- pre_pr integration: opt-in and never affects the exit code -------------


def test_pre_pr_queue_advisory_flag_invokes_runner_and_preserves_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    def fake_advisory(repo=None, record=None, repository_root=None):
        calls["repo"] = repo
        calls["record"] = record
        return _record(1)

    monkeypatch.setattr(pre_pr.verify_merge_gates, "main", lambda argv=None: 0)
    monkeypatch.setattr(pre_pr.check_conflict_markers, "main", lambda argv=None: 0)
    monkeypatch.setattr(pre_pr.check_pr_closing_board, "main", lambda argv=None: 0)
    monkeypatch.setattr(pre_pr.queue_advisory, "run_pre_pr_advisory", fake_advisory)

    assert pre_pr.main(["--queue-advisory", "--advisory-repo", "owner/repo"]) == 0
    assert calls["repo"] == "owner/repo"


def test_pre_pr_without_flag_skips_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    def should_not_run(**kwargs):
        pytest.fail("queue-advisory must not run without --queue-advisory")

    monkeypatch.setattr(pre_pr.verify_merge_gates, "main", lambda argv=None: 0)
    monkeypatch.setattr(pre_pr.check_conflict_markers, "main", lambda argv=None: 0)
    monkeypatch.setattr(pre_pr.check_pr_closing_board, "main", lambda argv=None: 0)
    monkeypatch.setattr(pre_pr.queue_advisory, "run_pre_pr_advisory", should_not_run)

    assert pre_pr.main([]) == 0
