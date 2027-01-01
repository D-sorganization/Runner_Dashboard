"""FC-027 (#5367) follow-up: the 24h checker must alarm when the *schedule* goes silent."""

from __future__ import annotations

import json
import math
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import check_merge_shepherd_24h as chk  # noqa: E402

SHEPHERD_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "merge-shepherd.yml"
_END = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_CADENCE = 20


def _stamps(*before_minutes: float) -> list[datetime]:
    return [_END - timedelta(minutes=m) for m in before_minutes]


def _window(hours: float = 24) -> tuple[datetime, datetime]:
    return _END - timedelta(hours=hours), _END


def _gaps(stamps: list[datetime], *, hours: float = 24, cadence: Any = _CADENCE, **kw: Any) -> tuple[str, ...]:
    start, end = _window(hours)
    return chk.schedule_gap_failures(stamps, window_start=start, window_end=end, cadence_minutes=cadence, **kw)


def _gap_lines(failures: tuple[str, ...]) -> list[str]:
    return [line for line in failures if line.startswith(("schedule_gap", "zero_runs", "history_truncated"))]


def _rows(*before_minutes: float) -> list[dict[str, object]]:
    return [
        {
            "databaseId": i + 1,
            "createdAt": (_END - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": "completed",
            "conclusion": "success",
            "event": "schedule",
        }
        for i, m in enumerate(before_minutes, start=1)
    ]


def _complete_log() -> str:
    return "```json\n" + json.dumps({"scan_ledger": [{"repo": chk.UPSTREAMDRIFT, "scan_complete": True}]}) + "\n```\n"


def test_272m_silence_alarms_and_names_window_and_bound() -> None:
    start, end = _window()
    failures = _gaps(_stamps(0, *range(272, 24 * 60, _CADENCE)))
    line = _gap_lines(failures)[0]
    assert len(_gap_lines(failures)) == 1 and line.startswith("schedule_gap") and "272" in line and "20" in line
    assert start.strftime("%Y-%m-%dT%H:%M") in line and end.strftime("%Y-%m-%dT%H:%M") in line


def test_healthy_cadence_and_single_skip_pass_while_multi_skip_alarms() -> None:
    all_ticks = list(range(0, 24 * 60, _CADENCE))
    assert _gaps(_stamps(*all_ticks)) == () and _gaps(_stamps(*[m for m in all_ticks if m != 60])) == ()
    assert _gap_lines(_gaps(_stamps(*[m for m in all_ticks if m not in (60, 80, 100, 120, 140, 160)])))


@pytest.mark.parametrize(
    ("before_minutes", "expected_min"),
    [((0, 20, 40), "1400"), ((0,), "1440"), (tuple(range(0, 1180, _CADENCE)), "280")],
)
def test_leading_edge_silence_at_window_start_alarms(before_minutes: tuple[int, ...], expected_min: str) -> None:
    failures = _gaps(_stamps(*before_minutes))
    assert len(_gap_lines(failures)) == 1 and failures[0].startswith("schedule_gap") and expected_min in failures[0]


def test_outage_straddling_window_start_alarms_via_prior_anchor() -> None:
    start, _ = _window()
    ticks = list(range(0, 24 * 60 - 20, _CADENCE))  # oldest in-window is start + 40m
    failures = _gaps(_stamps(*ticks), leading_anchor=start - timedelta(minutes=100))
    assert len(_gap_lines(failures)) == 1 and "140" in failures[0]


def test_zero_runs_tail_edge_and_truncated_empty_window() -> None:
    zero = _gaps([])
    assert len(_gap_lines(zero)) == 1 and zero[0].startswith("zero_runs") and "72" in zero[0]
    tail = _gaps(_stamps(12 * 60))
    assert len(_gap_lines(tail)) == 1 and tail[0].startswith("schedule_gap")
    trunc_empty = _gaps([], truncated=True)
    assert len(_gap_lines(trunc_empty)) == 1 and trunc_empty[0].startswith("history_truncated")


def test_anchored_silence_is_monotone_under_removing_any_in_window_stamp() -> None:
    start, end = _window(hours=4)
    with_hole = _stamps(0, 40, 120, 160)
    wide = chk.largest_silence_minutes(with_hole, window_end=end, leading_anchor=start)
    for drop_index in range(len(with_hole)):
        dropped = [s for idx, s in enumerate(with_hole) if idx != drop_index]
        assert chk.largest_silence_minutes(dropped, window_end=end, leading_anchor=start) >= wide


@pytest.mark.parametrize("cadence", [0, -5, 10_000, 2.5, float("nan"), float("inf"), True, "20", None])
def test_unusable_cadence_is_refused(cadence: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        _gaps(_stamps(0, 272), cadence=cadence)


def test_window_timestamp_anchor_and_flag_validation() -> None:
    start, end = _window()
    with pytest.raises(ValueError, match="window"):
        _gaps(_stamps(0, 20), hours=1)
    with pytest.raises(ValueError, match="timezone-aware"):
        _gaps([_END.replace(tzinfo=None), _END.replace(tzinfo=None)])
    with pytest.raises(ValueError, match="window_start"):
        chk.schedule_gap_failures(_stamps(0), window_start=end, window_end=start, cadence_minutes=_CADENCE)
    with pytest.raises(ValueError, match="leading_anchor"):
        _gaps(_stamps(0), leading_anchor=start + timedelta(minutes=1))
    with pytest.raises(ValueError, match="truncated"):
        _gaps(_stamps(0), leading_anchor=start, truncated=True)
    with pytest.raises(TypeError, match="truncated"):
        _gaps(_stamps(0), truncated=1)
    with pytest.raises(ValueError, match="non-empty"):
        chk.largest_silence_minutes([], window_end=_END)


@pytest.mark.parametrize("bad_hours", [0, -1, True, float("nan"), float("inf")])
def test_assess_window_rejects_invalid_hours_and_limit(bad_hours: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        chk.assess_window(hours=bad_hours, runner=lambda *a, **k: None)  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        chk.assess_window(limit=True, runner=lambda *a, **k: None)  # type: ignore[arg-type]


@pytest.mark.parametrize("cron", ["*/20 * * * *", "*/5 * * * *", "45 * * * *"])
def test_cron_minute_interval_accepts_intra_hour_crons(cron: str) -> None:
    assert isinstance(chk.cron_minute_interval(cron), int) and 0 < chk.cron_minute_interval(cron) <= 1440


@pytest.mark.parametrize("cron", ["", "*/0 * * * *", "not a cron", "*/20", "0 0 1 1 *"])
def test_unparseable_cron_is_rejected(cron: str) -> None:
    with pytest.raises(ValueError):
        chk.cron_minute_interval(cron)


def test_shepherd_cadence_uses_stdlib_only_and_matches_live_workflow(tmp_path: Path) -> None:
    assert SHEPHERD_WORKFLOW.is_file() and chk.shepherd_cadence_minutes(SHEPHERD_WORKFLOW) == 20
    source = (_REPO_ROOT / "scripts" / "check_merge_shepherd_24h.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(?:import|from)\s+yaml\b", source, flags=re.MULTILINE)
    assert re.search(r"schedule_gap", source) and "zero_runs" in source and "history_truncated" in source
    custom = tmp_path / "wf.yml"
    custom.write_text('on:\n  schedule:\n    # - cron: "*/5 * * * *"\n    - cron: "*/15 * * * *" # inline\n')
    assert chk.shepherd_cadence_minutes(custom) == 15
    missing = tmp_path / "no_sched.yml"
    missing.write_text("on:\n  workflow_dispatch:\n")
    with pytest.raises(ValueError):
        chk.shepherd_cadence_minutes(missing)


def test_main_fails_on_interior_leading_and_straddling_outages(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now_arg = _END.strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(chk, "_fetch_run_log", lambda run_id, **kw: _complete_log())
    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: _rows(0, *range(272, 24 * 60, _CADENCE)))
    assert chk.main(["--now", now_arg, "--cadence-minutes", "20"]) == 1
    rep = json.loads(capsys.readouterr().out)
    assert any(line.startswith("schedule_gap") and "272" in line for line in rep["failures"])
    assert rep["max_silence_minutes"] == 272.0 and not math.isnan(rep["max_silence_minutes"])
    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: _rows(0))
    assert chk.main(["--now", now_arg, "--cadence-minutes", "20"]) == 1
    assert any(line.startswith("schedule_gap") for line in json.loads(capsys.readouterr().out)["failures"])
    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: _rows(*range(0, 1420, _CADENCE), 1540))
    assert chk.main(["--now", now_arg, "--cadence-minutes", "20"]) == 1
    assert any(
        line.startswith("schedule_gap") and "140" in line for line in json.loads(capsys.readouterr().out)["failures"]
    )


def test_main_handles_truncation_and_healthy_anchors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now_arg = _END.strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(chk, "_fetch_run_log", lambda run_id, **kw: _complete_log())
    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: _rows(*range(0, 40 * _CADENCE, _CADENCE)))
    assert chk.main(["--now", now_arg, "--limit", "40", "--cadence-minutes", "20"]) == 1
    rep = json.loads(capsys.readouterr().out)
    assert rep["history_truncated"] is True and rep["max_silence_minutes"] == 20.0
    assert any(line.startswith("history_truncated") for line in rep["failures"])
    assert not any(line.startswith("schedule_gap") for line in rep["failures"])
    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: _rows(*range(10, 24 * 60, _CADENCE), 1450))
    assert chk.main(["--now", now_arg, "--cadence-minutes", "20"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["history_truncated"] is False and _gap_lines(tuple(rep["failures"])) == []
    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **kw: _rows(*range(0, 24 * 60, _CADENCE)))
    assert chk.main(["--now", now_arg, "--cadence-minutes", "20"]) == 0
    assert _gap_lines(tuple(json.loads(capsys.readouterr().out)["failures"])) == []
