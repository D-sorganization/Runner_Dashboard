"""#5400: unreadable scheduled-run metadata must fail the 24h coverage check closed.

Reproduced on the #5367 replay at 415c3c180: 24 hourly scheduled runs where run 13 has
an incomplete UpstreamDrift scan fails as expected, but changing *only* that run's
status to null/unknown made the checker pass — the row counted as in progress. An
unreadable ``createdAt`` silently dropped the run, and a non-object row was filtered
before the truncation check. Every such row must now produce a diagnostic failure
instead of hiding the outage.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "backend"))
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

from scripts import check_merge_shepherd_24h as checker  # noqa: E402

_START = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
_NOW = _START + timedelta(hours=23)
_BAD_RUN = 13


def _log(complete: bool) -> str:
    ledger = {"scan_ledger": [{"repo": checker.UPSTREAMDRIFT, "scan_complete": complete}]}
    return "```json\n" + json.dumps(ledger) + "\n```"


def _row(index: int, mutate: dict[str, object] | None, failed: int | None = _BAD_RUN) -> dict[str, object]:
    row: dict[str, object] = {
        "databaseId": index,
        "createdAt": (_START + timedelta(hours=index - 1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "completed",
        "conclusion": "failure" if index == failed else "success",
        "event": "schedule",
    }
    if mutate:
        for key, value in mutate.items():
            if value is ...:
                row.pop(key, None)
            else:
                row[key] = value
        # Live runs carry no conclusion (#5401); only an explicit mutate sets one.
        if "conclusion" not in mutate and row.get("status") != "completed":
            row["conclusion"] = None
    return row


def _rows(
    *, mutate: dict[str, object] | None = None, target: int = _BAD_RUN, failed: int | None = _BAD_RUN
) -> list[object]:
    """24 hourly scheduled ticks, run 13 with an incomplete scan, newest first."""
    return [_row(i, mutate if i == target else None, failed) for i in range(24, 0, -1)]


def _assess(
    rows: list[object],
    *,
    limit: int = 100,
    now: datetime = _NOW,
    fetches: list[int] | None = None,
    bad_run: int | None = _BAD_RUN,
) -> checker.WindowAssessment:
    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["run", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows))
        if cmd[1:3] == ["run", "view"]:
            if fetches is not None:
                fetches.append(int(cmd[3]))
            return subprocess.CompletedProcess(cmd, 0, _log(int(cmd[3]) != bad_run))
        raise AssertionError(f"unexpected gh call: {cmd}")

    return checker.assess_window(repo="org/project", runner=run, now=now, limit=limit)


def _failures(window: checker.WindowAssessment) -> tuple[str, ...]:
    return (*window.defects, *checker.evaluate_runs(window.assessments).failures)


def test_replay_baseline_fails_on_the_incomplete_scan_itself() -> None:
    window = _assess(_rows())
    assert window.defects == ()
    assert any(f"run {_BAD_RUN}: UpstreamDrift scan_complete=False" in line for line in _failures(window))


def test_clean_window_still_passes_the_metadata_check() -> None:
    window = _assess(_rows(target=0, failed=None), bad_run=None)
    assert window.defects == ()
    assert checker.evaluate_runs(window.assessments).ok is True


@pytest.mark.parametrize("mutate", [{"status": None}, {"status": ""}, {"status": "weird"}, {"status": 7}])
def test_null_or_unknown_in_window_status_fails_closed(mutate: dict[str, object]) -> None:
    window = _assess(_rows(mutate=mutate))
    assert window.skipped_in_progress == 0, "an unreadable status must not be counted as in progress"
    # Merged with #5401: a defect withholds all log fetches; main() fails on defects.
    assert window.assessments == []
    assert any(f"run {_BAD_RUN}" in line and "status" in line and "#5400" in line for line in window.defects)


@pytest.mark.parametrize(
    "mutate",
    [{"event": "schedule "}, {"event": " schedule"}, {"event": "schedule\n"}, {"event": ""}, {"event": None}],
)
def test_padded_or_blank_event_fails_closed(mutate: dict[str, object]) -> None:
    # #5401 / #5399 on main reject ``event != event.strip()``; a padded value must
    # not slip past the blank test into the ``event != "schedule"`` skip and hide
    # the run.
    window = _assess(_rows(mutate=mutate))
    assert window.assessments == []
    assert window.skipped_in_progress == 0
    assert any("invalid event" in line and "#5400" in line for line in window.defects)


@pytest.mark.parametrize("mutate", [{"createdAt": None}, {"createdAt": ...}, {"createdAt": ""}, {"createdAt": "soon"}])
def test_unreadable_created_at_fails_closed(mutate: dict[str, object]) -> None:
    window = _assess(_rows(mutate=mutate))
    assert window.assessments == []
    assert any(f"run {_BAD_RUN}" in line and "createdAt" in line and "#5400" in line for line in window.defects)


@pytest.mark.parametrize(
    "mutate", [{"databaseId": None}, {"databaseId": "abc"}, {"databaseId": 0}, {"databaseId": True}]
)
def test_invalid_completed_run_id_fails_without_a_coerced_log_fetch(mutate: dict[str, object]) -> None:
    fetches: list[int] = []
    window = _assess(_rows(mutate=mutate), fetches=fetches)
    assert any(str(_BAD_RUN) not in line and "run id" in line and "#5400" in line for line in window.defects)
    assert 0 not in fetches, "a log must never be fetched under a coerced run id"
    assert _BAD_RUN not in fetches
    # Merged with #5401: classification completes before any fetch, so an
    # unreadable listing fetches no logs at all.
    assert fetches == []


def test_non_object_row_fails_and_counts_toward_truncation() -> None:
    rows = _rows()
    rows[4] = "garbage"
    window = _assess(rows, limit=24)
    assert any("not an object" in line and "#5400" in line for line in window.defects)
    assert window.truncated, "an unreadable row must not hide that --limit stopped inside the window"


@pytest.mark.parametrize("live", sorted(checker.LIVE_STATUSES))
def test_recognized_live_runs_stay_skippable(live: str) -> None:
    window = _assess(_rows(mutate={"status": live}))
    assert window.defects == ()
    assert window.skipped_in_progress == 1
    assert _BAD_RUN not in [item.run_id for item in window.assessments]


def test_out_of_window_rows_stay_out_of_the_verdict() -> None:
    prior = {
        "databaseId": 25,
        "createdAt": (_START - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "completed",
        "conclusion": "success",
        "event": "schedule",
    }
    window = _assess(_rows() + [prior])
    assert window.defects == ()
    assert window.leading_anchor == _START - timedelta(hours=2)
    assert len(window.assessments) == 24


def test_main_exits_one_with_the_metadata_diagnostic(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(checker, "_list_scheduled_runs", lambda **kw: _rows(mutate={"status": None}))
    monkeypatch.setattr(checker, "_fetch_run_log", lambda run_id, **kw: _log(run_id != _BAD_RUN))
    code = checker.main(["--now", _NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), "--cadence-minutes", "60"])
    assert code == 1
    report = json.loads(capsys.readouterr().out)
    assert any("#5400" in line for line in report["failures"])
