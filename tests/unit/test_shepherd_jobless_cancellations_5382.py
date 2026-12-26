"""A cancelled, never-started tick cannot interrupt a Shepherd outage (#5382)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import check_merge_shepherd_24h as checker

_STALE = '{"guard": "run_age_clock", "status": "queue_stale"}'
_ZERO = '{"total_count": 0, "jobs": []}'


def _ledger(complete: bool) -> str:
    return json.dumps({"scan_ledger": [{"repo": checker.UPSTREAMDRIFT, "scan_complete": complete}]})


def _window(
    ticks: list[tuple[str, str]], *, jobs: str = _ZERO, api_exit: int | None = 0
) -> tuple[list[checker.RunAssessment], list[int]]:
    """Run the real history reader against newest-first gh responses."""
    lookups: list[int] = []
    start = datetime(2026, 12, 25, 16, tzinfo=UTC)
    rows = [
        {
            "databaseId": i,
            "event": "schedule",
            "createdAt": (start + timedelta(minutes=20 * i)).isoformat(),
            "status": "completed",
            "conclusion": conclusion,
        }
        for i, (conclusion, _) in enumerate(ticks, 1)
    ]

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["run", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(rows[::-1]))
        if cmd[1:3] == ["run", "view"]:
            log = ticks[int(cmd[3]) - 1][1]
            return subprocess.CompletedProcess(cmd, 0 if log else 1, log)
        assert cmd[1] == "api"
        assert not any("&" in arg for arg in cmd), "no gh arg may contain & (Windows .cmd splitting)"
        assert cmd[2:4] == ["--method", "GET"]
        assert "-f" in cmd and "filter=all" in cmd
        assert "-F" in cmd and "per_page=1" in cmd
        path = cmd[4]
        assert "?" not in path
        assert path.startswith("repos/org/project/actions/runs/") and path.endswith("/jobs")
        lookups.append(int(path.split("/")[-2]))
        if api_exit is None:
            raise subprocess.TimeoutExpired(cmd, 120)
        return subprocess.CompletedProcess(cmd, api_exit, jobs)

    window = checker.assess_window(repo="org/project", runner=run, now=datetime(2026, 12, 25, 20, tzinfo=UTC))
    return window.assessments, lookups


def test_seven_scheduled_ticks_without_work_escalate_together() -> None:
    runs, lookups = _window([("failure", _STALE), ("cancelled", "")] * 3 + [("failure", _STALE)])
    verdict = checker.evaluate_runs(runs)
    assert not verdict.ok
    assert any("7 consecutive" in line and "queue_stale" in line and "cancelled" in line for line in verdict.failures)
    assert sum("cancelled before starting" in line for line in verdict.failures) == 3
    assert sum("refused before scanning" in line for line in verdict.failures) == 4
    assert lookups == [6, 4, 2]
    assert not runs[1].refusal


def test_jobless_tick_does_not_erase_partial_history() -> None:
    partial = ("failure", _ledger(False))
    runs, _ = _window([partial, ("cancelled", ""), partial])
    assert any("repeated partial coverage" in line for line in checker.evaluate_runs(runs).failures)


@pytest.mark.parametrize(
    ("jobs", "exit_code"),
    [
        ('{"total_count": 1, "jobs": [{}]}', 0),
        ('{"total_count": 0, "jobs": [{}]}', 0),
        ('{"total_count": false, "jobs": []}', 0),
        ('{"jobs": []}', 0),
        ('{"total_count": 0}', 0),
        ("null", 0),
        ("invalid", 0),
        (_ZERO, 1),
        pytest.param(_ZERO, None, id="jobs-timeout"),
    ],
)
def test_unproven_cancellations_still_fail_as_missing_evidence(jobs: str, exit_code: int | None) -> None:
    stale = ("failure", _STALE)
    runs, _ = _window([stale, ("cancelled", ""), stale], jobs=jobs, api_exit=exit_code)
    failures = checker.evaluate_runs(runs).failures
    assert any("run 2: UpstreamDrift scan_complete missing" in line for line in failures)
    assert not any("queue_stale_streak" in line for line in failures)


def test_existing_evidence_and_uncancelled_log_gaps_need_no_jobs_lookup() -> None:
    runs, lookups = _window([("cancelled", _ledger(True)), ("cancelled", _STALE), ("failure", "")])
    assert not lookups
    assert runs[0].scan_complete[checker.UPSTREAMDRIFT]
    assert runs[1].refusal == "queue_stale"
    assert any("run 3: UpstreamDrift scan_complete missing" in line for line in checker.evaluate_runs(runs).failures)


@pytest.mark.parametrize(("platform", "wrapper"), [("linux", "gh"), ("win32", "gh.cmd")])
def test_jobs_lookup_uses_native_fleet_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, wrapper: str
) -> None:
    fleet = tmp_path / ".claude" / "fleet-gh" / "bin"
    fleet.mkdir(parents=True)
    for name in ("gh", "gh.cmd"):
        (fleet / name).touch()
    monkeypatch.delenv("MERGE_SHEPHERD_GH", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(checker.sys, "platform", platform)
    assert checker._default_gh() == str(fleet / wrapper)
