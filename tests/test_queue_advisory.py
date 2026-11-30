"""Unit tests for the opt-in merge-queue shadow advisory (#4684).

The advisory shadows the ``hold-label-gate`` check from ``ci-standard.yml``:
it predicts, before CI runs, whether the check will pass or fail purely from
the PR's labels, and records the timestamped prediction to a silent
append-only JSONL file keyed by ``(repo, merge_group_sha, check, attempt)``.
The panel guardrails for the pilot (``false alarms <= 1/20``, ``unknown <= 30%``,
``p95 added latency <= 60s``, stop on any missed failure) are only auditable once
the authoritative CI outcome is stored for the same key, so the outcome ledger,
its pairing against predictions and the reconciliation tallies are covered here.

Two of the panel's tracked metrics — review rounds per PR and median time-to-merge
— are PR-level facts no ``(repo, sha, check)`` row can carry, so they live in a
third append-only ledger and are tallied in the same offline ``--reconcile`` run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts import pre_pr
from scripts.queue_advisory import (
    ADVISORY_CHECK,
    CI_FAILURE,
    CI_OTHER,
    CI_SUCCESS,
    FALSE_ALARM_CAP,
    REASON_HOLD_LABEL,
    REASON_NO_HOLD_LABEL,
    REASON_UNAVAILABLE,
    UNKNOWN_CAP,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_UNKNOWN,
    Outcome,
    Prediction,
    PrRecord,
    Record,
    append_outcome,
    append_pr_record,
    append_record,
    compute_pr_metrics,
    fetch_pr_labels,
    load_outcomes,
    load_pr_records,
    load_records,
    main,
    normalize_ci_result,
    pair_predictions,
    predict,
    reconcile_records,
    record_advisory,
    render_pr_metrics,
    render_reconciliation,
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
    *,
    stamp: str = "2026-11-29T00:00:00+00:00",
    elapsed_s: float = 0.1,
) -> Record:
    return Record(
        timestamp=stamp,
        repo="owner/repo",
        merge_group_sha=sha,
        check=check,
        attempt=attempt,
        prediction=prediction,
        reason_code=reason_code,
        elapsed_s=elapsed_s,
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


# --- authoritative CI outcomes: recording ----------------------------------


def _outcome(
    ci_result: str = CI_SUCCESS,
    sha: str = "abc",
    stamp: str = "2026-11-29T01:00:00+00:00",
    check: str = ADVISORY_CHECK,
    repo: str = "owner/repo",
) -> Outcome:
    return Outcome(timestamp=stamp, repo=repo, merge_group_sha=sha, check=check, ci_result=ci_result)


def test_normalize_ci_result_buckets_github_conclusions() -> None:
    assert normalize_ci_result("SUCCESS") == CI_SUCCESS
    assert normalize_ci_result("  failure ") == CI_FAILURE
    assert normalize_ci_result("cancelled") == CI_OTHER
    assert normalize_ci_result("skipped") == CI_OTHER
    assert normalize_ci_result("") == CI_OTHER


def test_append_outcome_is_append_only_and_keyed(tmp_path: Path) -> None:
    path = tmp_path / "outcomes.jsonl"
    stamps = iter(["2026-11-29T00:00:00+00:00", "2026-11-29T00:05:00+00:00"])

    first = append_outcome(path, "owner/repo", "abc", ADVISORY_CHECK, CI_FAILURE, now=lambda: next(stamps))
    second = append_outcome(path, "owner/repo", "abc", ADVISORY_CHECK, CI_SUCCESS, now=lambda: next(stamps))

    assert (first.ci_result, second.ci_result) == (CI_FAILURE, CI_SUCCESS)
    rows = load_outcomes(path)
    assert [row.timestamp for row in rows] == ["2026-11-29T00:00:00+00:00", "2026-11-29T00:05:00+00:00"]
    assert all(row.merge_group_sha == "abc" and row.check == ADVISORY_CHECK for row in rows)


def test_load_outcomes_handles_missing_and_empty_file(tmp_path: Path) -> None:
    assert load_outcomes(tmp_path / "does-not-exist.jsonl") == []
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert load_outcomes(empty) == []


def test_append_outcome_rejects_an_unnormalised_result(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        append_outcome(tmp_path / "o.jsonl", "owner/repo", "abc", ADVISORY_CHECK, "it went fine")


# --- authoritative CI outcomes: pairing ------------------------------------


def test_pair_predictions_selects_the_latest_prediction_at_or_before_the_outcome() -> None:
    records = [
        _record(1, VERDICT_PASS, REASON_NO_HOLD_LABEL, stamp="2026-11-29T00:00:00+00:00"),
        _record(2, VERDICT_FAIL, REASON_HOLD_LABEL, stamp="2026-11-29T00:30:00+00:00"),
    ]
    paired = pair_predictions(records, [_outcome(ci_result=CI_SUCCESS, stamp="2026-11-29T02:00:00+00:00")])
    assert len(paired) == 1
    prediction_row, outcome_row = paired[0]
    assert prediction_row.attempt == 2
    assert outcome_row.ci_result == CI_SUCCESS


def test_pair_predictions_ignores_other_repositories_and_checks() -> None:
    records = [_record(1)]
    foreign_repo = _outcome(repo="other/repo")
    foreign_check = _outcome(check="other-check")
    assert pair_predictions(records, [foreign_repo, foreign_check]) == []


def test_pair_predictions_drops_an_outcome_that_precedes_every_prediction() -> None:
    records = [_record(1, stamp="2026-11-29T05:00:00+00:00")]
    assert pair_predictions(records, [_outcome(stamp="2026-11-29T01:00:00+00:00")]) == []


# --- authoritative CI outcomes: reconciliation -----------------------------


def test_reconcile_classifies_false_alarms_missed_failures_and_correct_calls() -> None:
    records = [
        _record(1, VERDICT_FAIL, REASON_HOLD_LABEL, sha="a", stamp="2026-11-29T00:00:00+00:00"),
        _record(1, VERDICT_PASS, REASON_NO_HOLD_LABEL, sha="b", stamp="2026-11-29T00:00:00+00:00"),
        _record(1, VERDICT_PASS, REASON_NO_HOLD_LABEL, sha="c", stamp="2026-11-29T00:00:00+00:00"),
    ]
    outcomes = [
        _outcome(CI_SUCCESS, sha="a", stamp="2026-11-29T01:00:00+00:00"),
        _outcome(CI_FAILURE, sha="b", stamp="2026-11-29T01:00:00+00:00"),
        _outcome(CI_SUCCESS, sha="c", stamp="2026-11-29T01:00:00+00:00"),
    ]
    recon = reconcile_records(records, outcomes)

    assert (recon.predictions, recon.outcomes, recon.paired, recon.judged) == (3, 3, 3, 3)
    assert recon.correct == 1
    assert recon.false_alarms == 1
    assert recon.missed_failures == 1
    assert recon.abstentions == 0
    assert recon.stop_required is True
    assert "missed_failure" in recon.breaches


def test_reconcile_counts_abstentions_without_blaming_them_as_missed_failures() -> None:
    records = [_record(1, VERDICT_UNKNOWN, REASON_UNAVAILABLE, stamp="2026-11-29T00:00:00+00:00")]
    recon = reconcile_records(records, [_outcome(CI_FAILURE, stamp="2026-11-29T01:00:00+00:00")])

    assert recon.abstentions == 1
    assert recon.missed_failures == 0
    assert recon.unknown_rate == pytest.approx(1.0)
    assert recon.stop_required is False


def test_reconcile_leaves_unjudgeable_outcomes_out_of_the_rate_denominators() -> None:
    records = [_record(1, VERDICT_PASS, sha="a"), _record(1, VERDICT_PASS, sha="b")]
    outcomes = [
        _outcome(CI_OTHER, sha="a", stamp="2026-11-29T01:00:00+00:00"),
        _outcome(CI_SUCCESS, sha="b", stamp="2026-11-29T01:00:00+00:00"),
    ]
    recon = reconcile_records(records, outcomes)

    assert (recon.paired, recon.judged, recon.unjudgeable) == (2, 1, 1)
    assert recon.correct == 1
    assert recon.false_alarm_rate == 0.0


def test_reconcile_reports_zeroed_metrics_without_data() -> None:
    recon = reconcile_records([], [])

    assert (recon.predictions, recon.paired, recon.judged) == (0, 0, 0)
    assert (recon.false_alarm_rate, recon.unknown_rate, recon.elapsed_p95_s) == (0.0, 0.0, 0.0)
    assert recon.insufficient_observations is True
    assert recon.breaches == ()


def test_reconcile_repeat_ejections_counts_extra_predictions_at_one_head() -> None:
    records = [
        _record(1, sha="a"),
        _record(2, sha="a"),
        _record(3, sha="a"),
        _record(1, sha="b"),
    ]
    recon = reconcile_records(records, [])

    assert recon.repeat_ejections == 2


def test_reconcile_added_latency_p95_uses_the_nearest_rank_and_caps_at_sixty_seconds() -> None:
    records = [_record(1, sha=f"s{index}", elapsed_s=float(index)) for index in range(1, 21)]
    assert reconcile_records(records, []).elapsed_p95_s == pytest.approx(19.0)

    slow = reconcile_records([_record(1, elapsed_s=61.0)], [])
    assert "latency_cap" in slow.breaches
    assert "latency_cap" not in reconcile_records([_record(1, elapsed_s=0.4)], []).breaches


def _prediction_ladder(size: int = 20, *, false_alarms: int = 0, unknown: int = 0) -> list[Record]:
    """``size`` predictions at distinct heads; the first few abstain or predict a hold."""
    rows: list[Record] = []
    for index in range(size):
        if index < unknown:
            verdict, reason = VERDICT_UNKNOWN, REASON_UNAVAILABLE
        elif index < unknown + false_alarms:
            verdict, reason = VERDICT_FAIL, REASON_HOLD_LABEL
        else:
            verdict, reason = VERDICT_PASS, REASON_NO_HOLD_LABEL
        rows.append(
            _record(
                1,
                verdict,
                reason,
                sha=f"sha{index}",
                stamp=f"2026-11-29T00:{index:02d}:00+00:00",
            )
        )
    return rows


def _outcome_ladder(size: int = 20, *, ci_result: str = CI_SUCCESS) -> list[Outcome]:
    return [_outcome(ci_result, sha=f"sha{index}", stamp="2026-11-29T01:00:00+00:00") for index in range(size)]


def test_reconcile_false_alarm_cap_is_inclusive_and_needs_twenty_judged_outcomes() -> None:
    at_cap = reconcile_records(_prediction_ladder(false_alarms=1), _outcome_ladder())
    assert (at_cap.judged, at_cap.false_alarms) == (20, 1)
    assert at_cap.false_alarm_rate == pytest.approx(FALSE_ALARM_CAP)
    assert at_cap.insufficient_observations is False
    assert "false_alarm_cap" not in at_cap.breaches
    assert "missed_failure" not in at_cap.breaches

    over_cap = reconcile_records(_prediction_ladder(false_alarms=2), _outcome_ladder())
    assert over_cap.false_alarm_rate > FALSE_ALARM_CAP
    assert over_cap.breaches == ("false_alarm_cap",)

    thin = reconcile_records(_prediction_ladder(size=19, false_alarms=2), _outcome_ladder(size=19))
    assert thin.insufficient_observations is True
    assert thin.breaches == ()


def test_reconcile_abstention_cap_breaches_above_thirty_percent() -> None:
    at_cap = reconcile_records(_prediction_ladder(unknown=6), _outcome_ladder())
    assert at_cap.unknown_rate == pytest.approx(UNKNOWN_CAP)
    assert at_cap.abstentions == 6
    assert "unknown_cap" not in at_cap.breaches

    over_cap = reconcile_records(_prediction_ladder(unknown=7), _outcome_ladder())
    assert over_cap.unknown_rate > UNKNOWN_CAP
    assert over_cap.breaches == ("unknown_cap",)


def test_render_reconciliation_states_the_guardrail_numbers() -> None:
    records = [_record(1, VERDICT_PASS), _record(1, VERDICT_FAIL, REASON_HOLD_LABEL, sha="b")]
    outcomes = [
        _outcome(CI_FAILURE, stamp="2026-11-29T01:00:00+00:00"),
        _outcome(CI_SUCCESS, sha="b", stamp="2026-11-29T01:00:00+00:00"),
    ]
    text = render_reconciliation(reconcile_records(records, outcomes))

    assert "paired: 2" in text
    assert "missed failures: 1" in text
    assert "false alarms: 1" in text
    assert "abstentions: 0" in text
    assert "repeat same-head ejections: 0" in text
    assert "observations insufficient" in text


# --- CLI: offline reconciliation never blocks or posts ----------------------


def test_main_record_outcome_appends_without_touching_the_predictions(tmp_path: Path) -> None:
    predictions = tmp_path / "advisory.jsonl"
    outcomes = tmp_path / "outcomes.jsonl"
    append_record(
        predictions, "owner/repo", "abc", ADVISORY_CHECK,
        Prediction(VERDICT_PASS, REASON_NO_HOLD_LABEL), 0.1,
        now=lambda: "2026-11-29T00:00:00+00:00",
    )

    argv = ["--record", str(predictions), "--outcome-record", str(outcomes), "--repo", "owner/repo", "--sha", "abc"]
    assert main([*argv, "--record-outcome", "failure"]) == 0

    assert load_outcomes(outcomes)[0].ci_result == CI_FAILURE
    assert len(load_records(predictions)) == 1


def test_main_normalises_a_non_terminal_conclusion_so_it_cannot_judge(tmp_path: Path) -> None:
    outcomes = tmp_path / "outcomes.jsonl"
    argv = ["--outcome-record", str(outcomes), "--repo", "owner/repo", "--sha", "abc"]

    assert main([*argv, "--record-outcome", "CANCELLED"]) == 0

    assert load_outcomes(outcomes)[0].ci_result == CI_OTHER
    assert reconcile_records([], load_outcomes(outcomes)).judged == 0


def test_main_reconcile_prints_the_tally_and_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    predictions = tmp_path / "advisory.jsonl"
    outcomes = tmp_path / "outcomes.jsonl"
    append_record(
        predictions, "owner/repo", "abc", ADVISORY_CHECK,
        Prediction(VERDICT_PASS, REASON_NO_HOLD_LABEL), 0.1,
        now=lambda: "2026-11-29T00:00:00+00:00",
    )
    append_outcome(
        outcomes, "owner/repo", "abc", ADVISORY_CHECK, CI_FAILURE,
        now=lambda: "2026-11-29T01:00:00+00:00",
    )

    assert main(["--record", str(predictions), "--outcome-record", str(outcomes), "--reconcile"]) == 0
    out = capsys.readouterr().out
    assert "missed failures: 1" in out
    assert "stop required: true" in out


# --- PR-level ledger: recording (review rounds, time-to-merge) --------------


def _pr_row(
    pr_number: int = 7,
    review_rounds: int = 2,
    opened_at: str = "2026-11-29T00:00:00+00:00",
    merged_at: str = "2026-11-29T02:00:00+00:00",
    *,
    repo: str = "owner/repo",
    stamp: str = "2026-11-29T03:00:00+00:00",
) -> PrRecord:
    return PrRecord(
        timestamp=stamp,
        repo=repo,
        pr_number=pr_number,
        review_rounds=review_rounds,
        opened_at=opened_at,
        merged_at=merged_at,
    )


def test_append_pr_record_writes_one_keyed_jsonl_row(tmp_path: Path) -> None:
    path = tmp_path / "prs.jsonl"
    row = append_pr_record(
        path,
        "owner/repo",
        7,
        2,
        "2026-11-29T00:00:00+00:00",
        "2026-11-29T02:00:00+00:00",
        now=lambda: "2026-11-29T03:00:00+00:00",
    )
    assert row.pr_number == 7
    data = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert data == {
        "timestamp": "2026-11-29T03:00:00+00:00",
        "repo": "owner/repo",
        "pr_number": 7,
        "review_rounds": 2,
        "opened_at": "2026-11-29T00:00:00+00:00",
        "merged_at": "2026-11-29T02:00:00+00:00",
    }


def test_append_pr_record_is_append_only(tmp_path: Path) -> None:
    path = tmp_path / "prs.jsonl"
    append_pr_record(path, "owner/repo", 7, 1, "", "", now=lambda: "2026-11-29T00:00:00+00:00")
    append_pr_record(path, "owner/repo", 7, 2, "", "2026-11-29T05:00:00+00:00", now=lambda: "2026-11-29T01:00:00+00:00")
    rows = load_pr_records(path)
    assert [row.review_rounds for row in rows] == [1, 2]


def test_load_pr_records_handles_missing_and_empty_file(tmp_path: Path) -> None:
    assert load_pr_records(tmp_path / "does-not-exist.jsonl") == []
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert load_pr_records(empty) == []


def test_append_pr_record_rejects_negative_review_rounds(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        append_pr_record(tmp_path / "p.jsonl", "owner/repo", 7, -1, "", "")


def test_append_pr_record_rejects_non_integer_rounds(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        append_pr_record(tmp_path / "p.jsonl", "owner/repo", 7, True, "", "")
    with pytest.raises(ValueError):
        append_pr_record(tmp_path / "p.jsonl", "owner/repo", 7, "2", "", "")


def test_append_pr_record_rejects_unparseable_stamps_before_writing(tmp_path: Path) -> None:
    path = tmp_path / "p.jsonl"
    with pytest.raises(ValueError):
        append_pr_record(path, "owner/repo", 7, 1, "yesterday", "")
    with pytest.raises(ValueError):
        append_pr_record(path, "owner/repo", 7, 1, "", "soon")
    assert not path.exists()


# --- PR-level ledger: tallies -----------------------------------------------


def test_compute_pr_metrics_is_zeroed_without_rows() -> None:
    metrics = compute_pr_metrics([])
    assert (metrics.prs_reported, metrics.merge_samples) == (0, 0)
    assert (metrics.median_time_to_merge_s, metrics.median_review_rounds) == (0.0, 0.0)
    assert metrics.max_review_rounds == 0


def test_compute_pr_metrics_median_time_to_merge_uses_sorted_middle_values() -> None:
    rows = [
        _pr_row(1, 1, "2026-11-29T00:00:00+00:00", "2026-11-29T01:00:00+00:00"),
        _pr_row(2, 1, "2026-11-29T00:00:00+00:00", "2026-11-29T03:00:00+00:00"),
        _pr_row(3, 1, "2026-11-29T00:00:00+00:00", "2026-11-29T02:00:00+00:00"),
    ]
    assert compute_pr_metrics(rows).median_time_to_merge_s == pytest.approx(7200.0)

    rows.append(_pr_row(4, 1, "2026-11-29T00:00:00+00:00", "2026-11-29T04:00:00+00:00"))
    assert compute_pr_metrics(rows).median_time_to_merge_s == pytest.approx(9000.0)


def test_compute_pr_metrics_judges_a_pr_on_its_latest_row() -> None:
    rows = [
        _pr_row(7, 1, stamp="2026-11-29T00:00:00+00:00"),
        _pr_row(7, 4, stamp="2026-11-29T01:00:00+00:00"),
        _pr_row(7, 2, stamp="2026-11-29T00:30:00+00:00"),
    ]
    metrics = compute_pr_metrics(rows)
    assert metrics.prs_reported == 1
    assert metrics.median_review_rounds == pytest.approx(4.0)
    assert metrics.max_review_rounds == 4


def test_compute_pr_metrics_separates_repositories() -> None:
    metrics = compute_pr_metrics([_pr_row(7, 1, repo="owner/repo"), _pr_row(7, 5, repo="other/repo")])
    assert metrics.prs_reported == 2
    assert metrics.median_review_rounds == pytest.approx(3.0)
    assert metrics.max_review_rounds == 5


def test_compute_pr_metrics_keeps_unmerged_prs_out_of_time_samples() -> None:
    rows = [
        _pr_row(1, 2, merged_at=""),
        _pr_row(2, 3, "2026-11-29T00:00:00+00:00", "2026-11-29T02:00:00+00:00"),
    ]
    metrics = compute_pr_metrics(rows)
    assert (metrics.prs_reported, metrics.merge_samples) == (2, 1)
    assert metrics.median_time_to_merge_s == pytest.approx(7200.0)


def test_compute_pr_metrics_drops_clock_skew_and_missing_open_stamps() -> None:
    rows = [
        _pr_row(1, 1, "2026-11-29T05:00:00+00:00", "2026-11-29T00:00:00+00:00"),
        _pr_row(2, 1, "", "2026-11-29T00:00:00+00:00"),
        _pr_row(3, 1, "2026-11-29T00:00:00+00:00", "2026-11-29T01:00:00+00:00"),
    ]
    metrics = compute_pr_metrics(rows)
    assert (metrics.prs_reported, metrics.merge_samples) == (3, 1)
    assert metrics.median_time_to_merge_s == pytest.approx(3600.0)


def test_compute_pr_metrics_accepts_naive_stamps_as_utc() -> None:
    rows = [_pr_row(1, 1, "2026-11-29T00:00:00", "2026-11-29T00:30:00")]
    assert compute_pr_metrics(rows).median_time_to_merge_s == pytest.approx(1800.0)


def test_render_pr_metrics_states_both_panel_numbers() -> None:
    rows = [
        _pr_row(1, 2, "2026-11-29T00:00:00+00:00", "2026-11-29T02:00:00+00:00"),
        _pr_row(2, 4, "2026-11-29T00:00:00+00:00", "2026-11-29T04:00:00+00:00"),
    ]
    text = render_pr_metrics(compute_pr_metrics(rows))
    assert "2 PR(s)" in text
    assert "median time-to-merge: 10800.0s (2 sample(s))" in text
    assert "review rounds per PR: median 3.0, max 4" in text


def test_render_pr_metrics_reports_not_available_without_merge_samples() -> None:
    text = render_pr_metrics(compute_pr_metrics([_pr_row(1, 1, merged_at="")]))
    assert "n/a (0 sample(s))" in text


# --- CLI: PR-level recording and the reconcile section -----------------------


def test_main_record_pr_appends_without_touching_other_ledgers(tmp_path: Path) -> None:
    predictions = tmp_path / "advisory.jsonl"
    outcomes = tmp_path / "outcomes.jsonl"
    prs = tmp_path / "prs.jsonl"
    append_record(
        predictions,
        "owner/repo",
        "abc",
        ADVISORY_CHECK,
        Prediction(VERDICT_PASS, REASON_NO_HOLD_LABEL),
        0.1,
        now=lambda: "2026-11-29T00:00:00+00:00",
    )

    argv = [
        "--record",
        str(predictions),
        "--outcome-record",
        str(outcomes),
        "--pr-record",
        str(prs),
        "--repo",
        "owner/repo",
    ]
    assert main([*argv, "--record-pr", "7", "--review-rounds", "2", "--merged-at", "2026-11-29T02:00:00+00:00"]) == 0

    rows = load_pr_records(prs)
    assert len(rows) == 1 and (rows[0].pr_number, rows[0].review_rounds) == (7, 2)
    assert rows[0].merged_at == "2026-11-29T02:00:00+00:00"
    assert len(load_records(predictions)) == 1
    assert load_outcomes(outcomes) == []


def test_main_record_pr_without_rounds_is_a_usage_error(tmp_path: Path) -> None:
    prs = tmp_path / "prs.jsonl"
    with pytest.raises(SystemExit):
        main(["--pr-record", str(prs), "--repo", "owner/repo", "--record-pr", "7"])
    assert not prs.exists()


def test_main_record_pr_rejects_a_malformed_stamp(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    prs = tmp_path / "prs.jsonl"
    rc = main(
        [
            "--pr-record",
            str(prs),
            "--repo",
            "owner/repo",
            "--record-pr",
            "7",
            "--review-rounds",
            "1",
            "--merged-at",
            "soon",
        ]
    )
    assert rc != 0
    assert not prs.exists()
    assert "queue-advisory" in capsys.readouterr().err


def test_main_reconcile_includes_the_pr_metrics_section(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    predictions = tmp_path / "advisory.jsonl"
    outcomes = tmp_path / "outcomes.jsonl"
    prs = tmp_path / "prs.jsonl"
    append_pr_record(
        prs,
        "owner/repo",
        7,
        3,
        "2026-11-29T00:00:00+00:00",
        "2026-11-29T02:00:00+00:00",
        now=lambda: "2026-11-29T03:00:00+00:00",
    )

    assert (
        main(["--record", str(predictions), "--outcome-record", str(outcomes), "--pr-record", str(prs), "--reconcile"])
        == 0
    )
    out = capsys.readouterr().out
    assert "queue-advisory reconciliation" in out
    assert "median time-to-merge: 7200.0s" in out
    assert "review rounds per PR: median 3.0, max 3" in out

