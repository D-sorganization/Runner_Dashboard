"""Only known live runs may be skipped when certifying scheduled history (#5400)."""

from __future__ import annotations

import json
import subprocess

import pytest

from scripts import check_merge_shepherd_24h as checker

_TICK = {"databaseId": 13, "event": "schedule", "createdAt": "2026-12-25T12:00:00Z", "status": "completed"}


def _check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: object, *, limit: int = 100
) -> tuple[int, dict, list[str]]:
    """Replay a healthy window with one additional record in the middle."""
    rows: list[object] = [
        dict(_TICK, databaseId=i + 1, createdAt=f"2026-12-25T{i:02d}:00:00Z") for i in range(24) if i != 12
    ]
    rows.insert(12, extra)
    fetched: list[str] = []

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["run", "list"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(rows[::-1]))
        assert args[:2] == ["run", "view"]
        fetched.append(args[2])
        ledger = [{"repo": checker.UPSTREAMDRIFT, "scan_complete": args[2] != "13"}]
        return subprocess.CompletedProcess(args, 0, json.dumps({"scan_ledger": ledger}))

    monkeypatch.setattr(checker, "_run_gh", run)
    code = checker.main(["--now", "2026-12-25T23:30:00Z", "--cadence-minutes", "60", "--limit", str(limit)])
    return code, json.loads(capsys.readouterr().out), fetched


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", None),
        ("status", "unexpected"),
        ("status", []),
        ("createdAt", None),
        ("createdAt", "unreadable"),
        ("createdAt", "2026-12-25"),
        ("databaseId", True),
        ("databaseId", 0),
        ("databaseId", -1),
        ("databaseId", 13.8),
        ("databaseId", "13"),
        ("databaseId", {}),
        ("event", None),
    ],
)
def test_bad_field_cannot_hide_a_failed_scan(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], field: str, value: object
) -> None:
    code, report, fetched = _check(monkeypatch, capsys, {**_TICK, field: value})
    assert code == 1 and report["ok"] is False
    assert field in report["failures"][0]
    assert all(int(run_id) > 13 for run_id in fetched)


def test_non_object_row_does_not_disappear(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    code, report, _ = _check(monkeypatch, capsys, None)
    assert code == 1 and "row" in report["failures"][0]


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "pending", "requested"])
def test_only_live_ticks_are_skipped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    code, report, fetched = _check(monkeypatch, capsys, dict(_TICK, status=status, conclusion=""))
    assert code == 0 and report["skipped_in_progress"] == 1 and report["scheduled_ticks"] == 24
    assert "13" not in fetched


def test_terminal_conclusion_cannot_be_masked_as_queued(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, report, _ = _check(monkeypatch, capsys, dict(_TICK, status="queued", conclusion="failure"))
    assert code == 1 and "conclusion" in report["failures"][0]


def test_completed_tick_still_needs_scan_evidence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, report, fetched = _check(monkeypatch, capsys, _TICK)
    assert code == 1 and "13" in fetched and "scan_complete=False" in report["failures"][0]


@pytest.mark.parametrize(
    "other", [{"event": "workflow_dispatch"}, dict(_TICK, createdAt="2026-12-26T01:00:00Z", status=None)]
)
def test_unrelated_runs_do_not_require_status_or_log(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], other: dict
) -> None:
    code, report, fetched = _check(monkeypatch, capsys, other)
    assert code == 0 and "13" not in fetched and report["scheduled_ticks"] == 23


def test_filtered_event_still_counts_towards_history_limit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, report, _ = _check(monkeypatch, capsys, {"event": "workflow_dispatch"}, limit=24)
    assert code == 1 and report["history_truncated"] is True
    assert any(reason.startswith("history_truncated") for reason in report["failures"])
