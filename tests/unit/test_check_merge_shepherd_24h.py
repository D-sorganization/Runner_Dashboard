"""Fixture-log tests for the read-only 24h Merge Shepherd checker (PR #5170)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import check_merge_shepherd_24h as chk  # noqa: E402


def _ledger_log(*, upstream_complete: bool, affine_complete: bool = True) -> str:
    payload = {
        "coverage_status": "complete" if (upstream_complete and affine_complete) else "partial",
        "scan_ledger": [
            {"repo": "D-sorganization/UpstreamDrift", "scan_complete": upstream_complete},
            {"repo": "D-sorganization/AffineDrift", "scan_complete": affine_complete},
        ],
    }
    return "noise line\n```json\n" + json.dumps(payload, indent=2, sort_keys=True) + "\n```\n"


@pytest.fixture
def complete_log() -> str:
    return _ledger_log(upstream_complete=True)


@pytest.fixture
def partial_log() -> str:
    return _ledger_log(upstream_complete=False)


def _run(run_id: int, log: str | None) -> chk.RunAssessment:
    text = log or ""
    return chk.RunAssessment(
        run_id=run_id,
        created_at="2026-12-18T00:00:00Z",
        scan_complete=chk.parse_scan_ledger(text),
        refusal=chk.parse_refusal(text),
    )


def test_parse_scan_ledger_reads_fixture_log(complete_log: str, partial_log: str) -> None:
    assert chk.parse_scan_ledger(complete_log)["D-sorganization/UpstreamDrift"] is True
    assert chk.parse_scan_ledger(partial_log)["D-sorganization/UpstreamDrift"] is False
    assert chk.parse_scan_ledger("no ledger here") == {}


def test_evaluate_passes_when_every_scheduled_run_is_complete(complete_log: str) -> None:
    verdict = chk.evaluate_runs([_run(1, complete_log), _run(2, complete_log)])
    assert verdict.ok is True
    assert verdict.failures == ()


def test_evaluate_fails_when_upstreamdrift_incomplete_in_any_run(partial_log: str, complete_log: str) -> None:
    verdict = chk.evaluate_runs([_run(1, complete_log), _run(2, partial_log)])
    assert verdict.ok is False
    assert any("UpstreamDrift" in failure for failure in verdict.failures)


def test_evaluate_fails_and_alerts_on_repeated_partial_coverage(partial_log: str) -> None:
    verdict = chk.evaluate_runs([_run(1, partial_log), _run(2, partial_log)])
    assert verdict.ok is False
    assert any("repeated" in failure.lower() for failure in verdict.failures)


def test_omitted_repo_preserves_only_its_observed_partial_scans() -> None:
    partial = _ledger_log(upstream_complete=True, affine_complete=False)
    omitted = json.dumps({"scan_ledger": [{"repo": chk.UPSTREAMDRIFT, "scan_complete": True}]})
    runs = [_run(1, partial), _run(2, omitted), _run(3, omitted)]
    assert chk.evaluate_runs(runs).ok  # Missing rows do not count as partials.

    verdict = chk.evaluate_runs([*runs, _run(4, partial)])
    assert not verdict.ok
    assert len(verdict.failures) == 1
    assert "repeated partial coverage: D-sorganization/AffineDrift scan_complete=False in 2 " in verdict.failures[0]


def test_only_same_repo_completion_resets_partial_scans(complete_log: str) -> None:
    partial = _ledger_log(upstream_complete=True, affine_complete=False)
    verdict = chk.evaluate_runs([_run(1, partial), _run(2, complete_log), _run(3, partial)])
    assert verdict.ok


def test_missing_upstream_row_still_fails_without_clearing_the_streak(partial_log: str) -> None:
    verdict = chk.evaluate_runs([_run(1, partial_log), _run(2, None), _run(3, partial_log)])
    assert any("run 2: UpstreamDrift scan_complete missing" in failure for failure in verdict.failures)
    assert any("repeated partial coverage: " + chk.UPSTREAMDRIFT in failure for failure in verdict.failures)


def test_evaluate_fails_when_no_scheduled_runs() -> None:
    verdict = chk.evaluate_runs([])
    assert verdict.ok is False
    assert any("no scheduled" in failure.lower() for failure in verdict.failures)


def test_evaluate_fails_when_log_missing_upstreamdrift_row() -> None:
    verdict = chk.evaluate_runs([_run(1, "```json\n{}\n```")])
    assert verdict.ok is False
    assert any("UpstreamDrift" in failure for failure in verdict.failures)


def test_main_fails_with_fixture_runner(
    partial_log: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = "2026-12-18T00:00:00Z"
    monkeypatch.setattr(
        chk,
        "_list_scheduled_runs",
        lambda **kw: [{"databaseId": 7, "createdAt": runs, "status": "completed", "event": "schedule"}],
    )
    monkeypatch.setattr(chk, "_fetch_run_log", lambda run_id, **kw: partial_log)
    assert chk.main(["--now", runs]) == 1
    assert "UpstreamDrift" in capsys.readouterr().out


def test_main_passes_with_complete_fixture_runner(complete_log: str, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = "2026-12-18T00:00:00Z"
    rows = [
        {"databaseId": 7 + h, "createdAt": f"2026-12-17T{h:02d}:00:00Z", "status": "completed", "event": "schedule"}
        for h in range(24)
    ]
    rows.append({"databaseId": 99, "createdAt": runs, "status": "completed", "event": "schedule"})
    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: rows)
    monkeypatch.setattr(chk, "_fetch_run_log", lambda run_id, **kw: complete_log)
    assert chk.main(["--now", runs]) == 0


def _refusal_log(status: str) -> str:
    payload = {
        "status": status,
        "guards": [
            {"guard": "run_age_clock", "status": status, "detail": "stamp_ahead_of_clock:3.0m"},
            {"guard": "holds_read", "status": "ok"},
        ],
    }
    return "noise line\n```json\n" + json.dumps(payload, indent=2, sort_keys=True) + "\n```\n"


def test_parse_refusal_names_only_a_run_age_refusal() -> None:
    for status in sorted(chk.REFUSAL_STATUSES):
        assert chk.parse_refusal(_refusal_log(status)) == status
    assert chk.parse_refusal(_ledger_log(upstream_complete=True)) == ""
    assert chk.parse_refusal("") == ""


@pytest.mark.parametrize("status", sorted(chk.REFUSAL_STATUSES))
@pytest.mark.parametrize("source", ("status", "run_age", "guards"))
def test_structural_refusal_overrides_complete_ledger(status: str, source: str) -> None:
    payload: dict[str, object] = {
        "scan_ledger": [{"repo": chk.UPSTREAMDRIFT, "scan_complete": True}],
    }
    if source == "status":
        payload["status"] = status
    elif source == "run_age":
        payload["run_age"] = {"status": status, "eligible": False}
    else:
        # JSON field order and diagnostic length cannot change the guard verdict.
        payload["guards"] = [{"status": status, "detail": "x" * 800, "guard": "run_age_clock"}]
    log = json.dumps(payload, indent=2)
    assert chk.parse_scan_ledger(log)[chk.UPSTREAMDRIFT] is True
    assessment = _run(7, log)
    assert assessment.refusal == status
    verdict = chk.evaluate_runs([assessment])
    assert not verdict.ok
    assert any(status in failure and "refused before scanning" in failure for failure in verdict.failures)


@pytest.mark.parametrize(
    "unrelated",
    (
        {"diagnostic": {"status": "queue_stale"}},
        {"guards": [{"guard": "holds_read", "status": "queue_stale"}]},
        {"diagnostic": {"guard": "run_age_clock", "status": "queue_stale"}},
    ),
)
def test_unrelated_nested_status_does_not_refuse_complete_scan(unrelated: dict[str, object]) -> None:
    payload = {
        "scan_ledger": [{"repo": chk.UPSTREAMDRIFT, "scan_complete": True}],
        **unrelated,
    }
    log = json.dumps(payload, indent=2)
    assert chk.parse_refusal(log) == ""
    assert chk.evaluate_runs([_run(7, log)]).ok


@pytest.mark.parametrize("status", sorted(chk.REFUSAL_STATUSES))
def test_a_refused_run_is_its_own_state_not_success_and_not_partial_coverage(status: str) -> None:
    verdict = chk.evaluate_runs([_run(7, _refusal_log(status))])
    assert verdict.ok is False
    assert any(status in failure and "refused before scanning" in failure for failure in verdict.failures)
    assert not any("scan_complete" in failure for failure in verdict.failures)


def test_a_refusal_between_partials_does_not_mask_repeated_partial_coverage(partial_log: str) -> None:
    """A run that did no work is neither credit nor debit (#5367, spec invariant 9).

    The observed starvation is partial(3) alternating with queue_stale(4): every run
    that scanned left UpstreamDrift incomplete, yet the old streak logic reset on the
    refused runs, so the repeated-partial alarm never fired across the whole outage.
    """
    verdict = chk.evaluate_runs([_run(1, partial_log), _run(2, _refusal_log("queue_stale")), _run(3, partial_log)])
    assert any("repeated partial coverage" in failure for failure in verdict.failures)


def test_a_complete_scan_still_resets_the_partial_streak(partial_log: str, complete_log: str) -> None:
    """The carry is over no-work runs only; a completed scan clears the regression."""
    verdict = chk.evaluate_runs([_run(1, partial_log), _run(2, _refusal_log("queue_stale")), _run(3, complete_log)])
    assert not any("repeated partial coverage" in failure for failure in verdict.failures)


def test_consecutive_refusals_escalate_once_as_a_starvation_streak() -> None:
    """13-run queue_stale streaks on #5367 exited per-run only; the streak itself is
    the finding the alarm must name so the lane is escalated, not blind-retried."""
    verdict = chk.evaluate_runs([_run(n, _refusal_log("queue_stale")) for n in (1, 2, 3)])
    escalations = [failure for failure in verdict.failures if "queue_stale_streak" in failure]
    assert len(escalations) == 1
    assert "3 consecutive" in escalations[0]
    # The per-run refusal lines stay: the escalation supplements, never replaces them.
    assert sum("refused before scanning" in failure for failure in verdict.failures) == 3


@pytest.mark.parametrize("count", (1, 2))
def test_short_refusal_bursts_do_not_escalate(count: int) -> None:
    """Below the streak threshold the alarm stays per-run — no alert fatigue (#5367 §6)."""
    verdict = chk.evaluate_runs([_run(n, _refusal_log("queue_stale")) for n in range(1, count + 1)])
    assert not any("queue_stale_streak" in failure for failure in verdict.failures)
    assert sum("refused before scanning" in failure for failure in verdict.failures) == count


def test_a_complete_scan_breaks_the_starvation_streak(partial_log: str) -> None:
    """Only *consecutive* no-work runs escalate; recovery resets the streak."""
    verdict = chk.evaluate_runs(
        [
            _run(1, _refusal_log("queue_stale")),
            _run(2, _refusal_log("queue_stale")),
            _run(3, partial_log),
            _run(4, _refusal_log("queue_stale")),
        ]
    )
    assert not any("queue_stale_streak" in failure for failure in verdict.failures)


def test_refusal_vocabulary_matches_the_pass_exit_codes() -> None:
    import merge_shepherd_pass as msp

    assert chk.REFUSAL_STATUSES == frozenset(msp.RUN_AGE_EXIT_CODES)
    assert msp.pass_state_for_exit_code(msp.EXIT_CLOCK_FUTURE) == "clock_future"


def test_a_hung_gh_reaches_main_as_the_documented_oserror() -> None:
    """``_list_scheduled_runs`` promises ``OSError`` on *any* gh failure (#5367).

    The hourly alarm this issue schedules runs on the starved bulk lane, where a
    ``gh`` call can stall; ``subprocess.TimeoutExpired`` is a ``SubprocessError``,
    not an ``OSError``, so without the conversion the scheduled job dies with a
    traceback instead of the JSON verdict ``main`` prints.
    """

    def _hung(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["gh", "run", "list"], timeout=120)

    with pytest.raises(OSError, match="timed out"):
        chk._run_gh(["run", "list"], runner=_hung)


def test_main_reports_a_timed_out_gh_as_a_json_checker_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _hung(**kwargs: object) -> list[dict[str, object]]:
        raise OSError("gh run list timed out after 120s")

    monkeypatch.setattr(chk, "_list_scheduled_runs", _hung)
    assert chk.main([]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "timed out" in payload["failures"][0]


@pytest.mark.parametrize(
    ("partial_ids", "stale_ids", "expected_alarm"),
    [
        ({1, 2}, set(), "repeated partial coverage"),
        ({1, 3}, set(), None),
        (set(), {1, 2, 3}, "queue_stale_streak"),
        (set(), {1, 3, 4}, None),
    ],
)
def test_streaks_follow_instants_across_utc_offsets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    partial_ids: set[int],
    stale_ids: set[int],
    expected_alarm: str | None,
) -> None:
    """Run 2 is 10:20 UTC. Sorting the raw strings moves it after the recovery at 11:00."""
    times = ("10:00:00Z", "13:20:00+03:00", "10:40:00Z", "11:00:00Z")
    rows = [
        {"databaseId": i, "createdAt": f"2026-12-18T{stamp}", "status": "completed", "event": "schedule"}
        for i, stamp in enumerate(times, 1)
    ]

    def log(run_id: int, **kwargs: object) -> str:
        if run_id in stale_ids:
            return _refusal_log("queue_stale")
        return _ledger_log(upstream_complete=True, affine_complete=run_id not in partial_ids)

    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: rows[::-1])
    monkeypatch.setattr(chk, "_fetch_run_log", log)
    result = chk.main(["--now", "2026-12-18T11:00:00Z", "--hours", "1.25", "--cadence-minutes", "20"])
    report = json.loads(capsys.readouterr().out)
    alarms = [f for f in report["failures"] if not f.startswith("run ")]
    if expected_alarm:
        assert len(alarms) == 1 and expected_alarm in alarms[0]
    else:
        assert alarms == []
    assert result == int(bool(stale_ids or expected_alarm))
    assert [run["created_at"] for run in report["runs"]] == [row["createdAt"] for row in rows]


@pytest.mark.parametrize("failed_read", ["nonzero", "timeout"])
def test_log_read_failures_are_distinct_from_missing_scan_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], complete_log: str, failed_read: str
) -> None:
    """Log loss must not erase the next tick or certify a failed read's partial output."""
    rows = [
        {"databaseId": i, "createdAt": f"2026-12-18T{hour}", "status": "completed", "event": "schedule"}
        for i, hour in enumerate(("10:00:00Z", "10:20:00Z", "10:40:00Z", "11:00:00Z"), 1)
    ]

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert cmd[1:3] == ["run", "view"]
        if cmd[3] == "1":
            if failed_read == "timeout":
                raise subprocess.TimeoutExpired(cmd, 120, stderr="private error")
            return subprocess.CompletedProcess(cmd, 1, complete_log, "private error")
        logs = {"2": " \n\t", "3": '{"scan_ledger":[]}', "4": complete_log}
        return subprocess.CompletedProcess(cmd, 0, logs[cmd[3]])

    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: rows)
    monkeypatch.setattr(chk.subprocess, "run", run)
    assert chk.main(["--now", "2026-12-18T11:00:00Z", "--hours", "1.25", "--cadence-minutes", "20"]) == 1
    output = capsys.readouterr().out
    assert "private error" not in output
    report = json.loads(output)
    assert report["failures"] == [
        "run 1: UpstreamDrift scan_complete missing from log "
        "(log_unavailable: the log fetch failed, so this tick's coverage is unverified) (#5447)",
        "run 2: UpstreamDrift scan_complete missing from log "
        "(log_empty: the fetched log was blank, so this tick's coverage is unverified) (#5447)",
        "run 3: UpstreamDrift scan_complete missing from log",
    ]
    assert [row["log_error"] for row in report["runs"]] == ["unavailable", "empty", "", ""]
    assert [row["upstream_complete"] for row in report["runs"]] == [None, None, None, True]
