"""Regression tests for Runner_Dashboard#5065: a renamed/unavailable repo (HTTP 422) is skipped, not fatal."""

from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from staff.scheduler_issue_pick import fetch_open_issues, is_repo_unavailable_error, pick_issue_target

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 9, 23, 5, tzinfo=TZ)


def _role(repos: tuple[str, ...]) -> Any:
    return SimpleNamespace(name="issue-remediator", repos=repos)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("gh: Unprocessable Entity (HTTP 422)", True),
        ("HTTP 422: Validation Failed", True),
        ("gh: Not Found (HTTP 404)", False),
        ("timeout", False),
        (None, False),
    ],
)
def test_is_repo_unavailable_error(error: str | None, expected: bool) -> None:
    assert is_repo_unavailable_error(error) is expected


def test_fetch_open_issues_surfaces_422_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(path: str, method: str = "GET") -> Any:
        raise RuntimeError("gh: Unprocessable Entity (HTTP 422)")

    monkeypatch.setattr("staff.claim_guard._gh_cli", boom)
    issues, err = fetch_open_issues("Operations_Manual_and_Training")
    assert issues == []
    assert is_repo_unavailable_error(err)


def test_pick_skips_422_repo_and_picks_next(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr("staff.claim_guard.scheduler_blocker", lambda *a, **kw: "")
    repos = ("Operations_Manual_and_Training", "Tools")

    def fetch_open(repo: str) -> tuple[list[dict[str, Any]], str | None]:
        if repo == "Operations_Manual_and_Training":
            return [], "gh: Unprocessable Entity (HTTP 422)"
        return [{"number": 7, "labels": []}], None

    with caplog.at_level(logging.INFO, logger="dashboard.staff.scheduler"):
        target = pick_issue_target(
            _role(repos), NOW, fetch_open=fetch_open, fetch_claim=lambda r, n: {"available": True, "held": False}
        )
    assert target == ("Tools", 7)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_pick_reports_422_as_skipped_when_nothing_else(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="dashboard.staff.scheduler"):
        target = pick_issue_target(
            _role(("Operations_Manual_and_Training",)),
            NOW,
            fetch_open=lambda repo: ([], "gh: Unprocessable Entity (HTTP 422)"),
        )
    assert target == (None, None)
    assert "repo unavailable (HTTP 422), skipped" in caplog.text
