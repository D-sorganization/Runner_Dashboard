"""Board Decision D3 (#3048): epic-labelled issues are ineligible for issue-remediator auto-dispatch.

The original fix (#4657) was silently reverted by an unrelated stale-base squash (#4725), which
also deleted its test. This module keeps the guard in a dedicated file so it is not collateral
damage of edits to the #4650 lock tests again.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from staff.scheduler_issue_pick import ISSUE_REMEDIATOR_SKIP_LABELS, pick_issue_target

TZ = ZoneInfo("America/Los_Angeles")


def _role(name: str = "issue-remediator") -> Any:
    return SimpleNamespace(name=name, repos=("Runner_Dashboard",))


def _pick(role: Any, issues: list[dict[str, Any]], claim_calls: list[int]) -> Any:
    def _fetch_claim(_repo: str, issue: int) -> dict[str, Any]:
        claim_calls.append(issue)
        return {"available": True, "held": False}

    return pick_issue_target(
        role,
        datetime(2026, 11, 28, 23, 5, tzinfo=TZ),
        fetch_open=lambda _repo: (issues, None),
        fetch_claim=_fetch_claim,
    )


@pytest.fixture(autouse=True)
def _no_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("staff.claim_guard.scheduler_blocker", lambda *a, **kw: "")


@pytest.mark.parametrize("epic_label", ["epic", "type:epic", "Epic"])
def test_issue_remediator_skips_epic_labelled_issues(epic_label: str) -> None:
    issues = [
        {"number": 3048, "labels": [{"name": epic_label}, {"name": "high"}]},
        {"number": 3049, "labels": [{"name": "medium"}]},
    ]
    claim_calls: list[int] = []
    assert _pick(_role(), issues, claim_calls) == ("Runner_Dashboard", 3049)
    assert claim_calls == [3049]


def test_issue_remediator_returns_none_when_only_epics_open() -> None:
    issues = [{"number": 3048, "labels": [{"name": "epic"}, {"name": "type:epic"}]}]
    claim_calls: list[int] = []
    assert _pick(_role(), issues, claim_calls) == (None, None)
    assert claim_calls == []


def test_epic_skip_labels_are_declared() -> None:
    assert {"epic", "type:epic"} <= ISSUE_REMEDIATOR_SKIP_LABELS
