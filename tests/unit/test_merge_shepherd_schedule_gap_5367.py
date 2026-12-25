"""FC-027 (#5367) follow-up: the 24h checker must alarm when the *schedule* goes silent.

Evidence on #5367: 118 of 477 scheduled shepherd runs failed since 2026-12-19 and the
**longest gap was 272 minutes** with no run at all. The checker only judged runs that
exist, so a window whose healthy neighbours bracket a 272-minute silence returned
``ok=True``: the loudest symptom on the issue (spec case 9, ``schedule_gap``) was the
one failure mode the alarm could not raise, and a schedule that is disabled or silently
skipped (spec §10 mode 1) looked like a clean pass.
"""

from __future__ import annotations

import json
import math
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import check_merge_shepherd_24h as chk  # noqa: E402

SHEPHERD_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "merge-shepherd.yml"
_END = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_CADENCE = 20


def _stamps(*before_minutes: float) -> list[datetime]:
    """Scheduled-run stamps, newest first, as ``assess_window`` would hand them over."""
    return [_END - timedelta(minutes=m) for m in before_minutes]


def _window(hours: float = 24) -> tuple[datetime, datetime]:
    return _END - timedelta(hours=hours), _END


def _gap_lines(failures: tuple[str, ...]) -> list[str]:
    return [line for line in failures if line.startswith(("schedule_gap", "zero_runs"))]


# --------------------------------------------------------------------------------------
# Section 3/§7 case 9: the silence itself is the finding.
# --------------------------------------------------------------------------------------


def test_a_272_minute_silence_between_healthy_ticks_is_a_schedule_gap() -> None:
    """The measured #5367 gap: two on-time ticks 272 minutes apart must alarm.

    Both neighbours scanned completely, so run-level judging has nothing to say; only a
    schedule-level check sees that thirteen expected ticks never fired.
    """
    start, end = _window()
    failures = chk.schedule_gap_failures(_stamps(0, 272), window_start=start, window_end=end, cadence_minutes=_CADENCE)
    assert len(_gap_lines(failures)) == 1
    assert "schedule_gap" in failures[0]


def test_healthy_ticks_at_the_cron_cadence_are_not_an_alarm() -> None:
    """Threshold alignment (spec §4): the normal upper tail must never alarm.

    A ``*/20`` lane is expected to space its ticks at ~20 min, and GitHub may delay one
    dispatch; a checker that alarmed on ordinary spacing would be muted within a day
    (spec §6 alert fatigue), which is how the outage stayed invisible.
    """
    start, end = _window()
    ticks = [minutes for minutes in range(0, 24 * 60, _CADENCE)]
    failures = chk.schedule_gap_failures(_stamps(*ticks), window_start=start, window_end=end, cadence_minutes=_CADENCE)
    assert failures == ()


def test_a_single_missed_tick_is_tolerated_but_a_longer_silence_alarms() -> None:
    """One skipped tick is ordinary scheduler jitter; a multi-tick silence is not."""
    start, end = _window()
    one_skip = _stamps(0, 20, 40, 80, 100)  # a 40-minute hole = exactly one missed tick
    assert chk.schedule_gap_failures(one_skip, window_start=start, window_end=end, cadence_minutes=_CADENCE) == ()
    four_skipped = _stamps(0, 20, 40, 180, 200)  # a 140-minute hole = seven missing ticks
    assert _gap_lines(
        chk.schedule_gap_failures(four_skipped, window_start=start, window_end=end, cadence_minutes=_CADENCE)
    )


# --------------------------------------------------------------------------------------
# Section 1: the alarm record names the window, the measurement and the bound.
# --------------------------------------------------------------------------------------


def test_the_gap_alarm_names_the_window_the_observed_silence_and_the_bound() -> None:
    start, end = _window()
    failures = chk.schedule_gap_failures(_stamps(0, 272), window_start=start, window_end=end, cadence_minutes=_CADENCE)
    line = _gap_lines(failures)[0]
    assert "272" in line, "the observed silence must be stated (spec case 9: max_gap_minutes = 272)"
    assert "20" in line, "the cadence the bound derives from must be stated (spec §4)"
    assert start.strftime("%Y-%m-%dT%H:%M") in line and end.strftime("%Y-%m-%dT%H:%M") in line, (
        "closed-open window bounds must be explicit, never an implicit 'now' (spec §1)"
    )


def test_a_window_with_no_fired_tick_alarms_zero_runs() -> None:
    """Spec case 5/7: a disabled or branch-misaligned schedule emits no rows at all."""
    start, end = _window()
    failures = chk.schedule_gap_failures([], window_start=start, window_end=end, cadence_minutes=_CADENCE)
    assert len(_gap_lines(failures)) == 1
    assert failures[0].startswith("zero_runs")
    assert "72" in failures[0], "the record must state how many ticks were expected (#5367: 41 of 72)"


def test_a_schedule_that_stops_reporting_alarms_on_the_tail_edge() -> None:
    """Spec §10 mode 1: the last run is 12h old, so nothing after it proves the lane lives."""
    start, end = _window()
    failures = chk.schedule_gap_failures(_stamps(12 * 60), window_start=start, window_end=end, cadence_minutes=_CADENCE)
    assert len(_gap_lines(failures)) == 1
    assert failures[0].startswith("schedule_gap")


# --------------------------------------------------------------------------------------
# Section 9 invariants: the check fails closed and cannot be starved into a false pass.
# --------------------------------------------------------------------------------------


def test_dropping_a_stamp_can_only_widen_a_silence_never_shrink_it() -> None:
    """Unparseable rows are dropped upstream, so silence must be monotone under removal.

    A row whose ``createdAt`` gh will not decode is skipped (spec: never count a run you
    cannot place in time). That must degrade towards alarming, because a checker that
    reads a dropped stamp as "the gap was shorter" could report a clean pass over a real
    outage.
    """
    start, end = _window()
    with_hole = _stamps(0, 40, 120, 160)
    dropped = [stamp for stamp in with_hole if stamp != with_hole[2]]
    wide = chk.largest_silence_minutes(with_hole, window_end=end)
    narrower = chk.largest_silence_minutes(dropped, window_end=end)
    assert narrower >= wide
    assert _gap_lines(chk.schedule_gap_failures(dropped, window_start=start, window_end=end, cadence_minutes=_CADENCE))


def test_the_gap_bound_must_fit_inside_the_measurement_window() -> None:
    """A bound wider than the window can never trip, so the check would be blind (spec §4)."""
    start, end = _window(hours=1)
    with pytest.raises(ValueError, match="window"):
        chk.schedule_gap_failures(_stamps(0, 20), window_start=start, window_end=end, cadence_minutes=_CADENCE)


@pytest.mark.parametrize("cadence", [0, -5, 10_000, 2.5, float("nan"), float("inf"), True, "20", None])
def test_an_unusable_cadence_is_refused_rather_than_guessed(cadence: object) -> None:
    """The bound traces to the configured cadence, so a junk cadence must fail closed."""
    start, end = _window()
    with pytest.raises((TypeError, ValueError)):
        chk.schedule_gap_failures(_stamps(0, 272), window_start=start, window_end=end, cadence_minutes=cadence)  # type: ignore[arg-type]


def test_timestamps_must_be_utc_aware_and_ordered() -> None:
    start, end = _window()
    naive = [_END.replace(tzinfo=None), _END.replace(tzinfo=None)]
    with pytest.raises(ValueError, match="timezone-aware"):
        chk.schedule_gap_failures(naive, window_start=start, window_end=end, cadence_minutes=_CADENCE)
    with pytest.raises(ValueError, match="window_start"):
        chk.schedule_gap_failures(_stamps(0), window_start=end, window_end=start, cadence_minutes=_CADENCE)


def test_largest_silence_needs_a_stamp_to_measure_from() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        chk.largest_silence_minutes([], window_end=_END)


# --------------------------------------------------------------------------------------
# Section 4: the cadence is derived from the workflow, never hardcoded beside it.
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("cron", ["*/20 * * * *", "*/5 * * * *", "45 * * * *"])
def test_cron_minute_interval_reads_the_shepherd_cadence(cron: str) -> None:
    minutes = chk.cron_minute_interval(cron)
    assert isinstance(minutes, int)
    assert 0 < minutes <= 1440


@pytest.mark.parametrize("cron", ["", "*/0 * * * *", "not a cron", "*/20", "0 0 1 1 *"])
def test_an_unparseable_cron_is_rejected(cron: str) -> None:
    with pytest.raises(ValueError):
        chk.cron_minute_interval(cron)


def test_the_derived_cadence_matches_the_live_shepherd_workflow() -> None:
    """Wiring guard: the gap bound must follow the real cron, not a stale constant.

    If someone re-times the lane to ``*/30`` and the checker keeps assuming 20 minutes,
    every quiet 30-minute tick becomes a false alarm and the real outages are muted.
    """
    assert SHEPHERD_WORKFLOW.is_file(), "merge-shepherd.yml must exist to derive the cadence"
    assert chk.shepherd_cadence_minutes(SHEPHERD_WORKFLOW) == chk.cron_minute_interval("*/20 * * * *")


# --------------------------------------------------------------------------------------
# Integration: the scheduled job must exit non-zero on a silent schedule.
# --------------------------------------------------------------------------------------


def _rows(*before_minutes: float) -> list[dict[str, object]]:
    return [
        {
            "databaseId": index,
            "createdAt": (_END - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": "completed",
            "event": "schedule",
        }
        for index, minutes in enumerate(before_minutes)
    ]


def _complete_log() -> str:
    payload = {"scan_ledger": [{"repo": chk.UPSTREAMDRIFT, "scan_complete": True}]}
    return "```json\n" + json.dumps(payload, sort_keys=True) + "\n```\n"


def test_main_fails_when_the_ticks_themselves_are_missing(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """Every listed run scanned perfectly, yet 272 minutes went by: exit 1, and name it."""

    def _list(**kwargs: object) -> list[dict[str, object]]:
        return _rows(0, 272, 292, 312)

    monkeypatch.setattr(chk, "_list_scheduled_runs", _list)
    monkeypatch.setattr(chk, "_fetch_run_log", lambda run_id, **kwargs: _complete_log())
    assert chk.main(["--now", _END.strftime("%Y-%m-%dT%H:%M:%SZ"), "--cadence-minutes", "20"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert any(line.startswith("schedule_gap") for line in report["failures"])
    assert report["window_start_utc"] == (_END - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert report["window_end_utc"] == _END.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert report["scheduled_ticks"] == 4
    assert report["cadence_minutes"] == 20
    assert not math.isnan(report["max_silence_minutes"])


def test_main_still_passes_a_healthy_window(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """No regression for the alarm as shipped: on-time complete ticks exit 0."""

    def _list(**kwargs: object) -> list[dict[str, object]]:
        return _rows(*[minutes for minutes in range(0, 24 * 60, _CADENCE)])

    monkeypatch.setattr(chk, "_list_scheduled_runs", _list)
    monkeypatch.setattr(chk, "_fetch_run_log", lambda run_id, **kwargs: _complete_log())
    assert chk.main(["--now", _END.strftime("%Y-%m-%dT%H:%M:%SZ"), "--cadence-minutes", "20"]) == 0
    assert _gap_lines(tuple(json.loads(capsys.readouterr().out)["failures"])) == []


def test_the_gap_check_is_documented_in_the_checker_help() -> None:
    """The alarm's contract is its docstring: an operator reads what it checks."""
    source = (_REPO_ROOT / "scripts" / "check_merge_shepherd_24h.py").read_text(encoding="utf-8")
    assert re.search(r"schedule_gap", source)
    assert "zero_runs" in source
