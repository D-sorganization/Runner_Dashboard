"""Related-issue awareness block (#4947): seven acceptance tests from the issue.

The block is advisory context for a coding agent already assigned an issue. It must
never turn a cold upstream fetch into prompt latency, never show more than five
items or 250 tokens, and never expose a held item's body text.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from coordination import issue_list_cache, related_issues
from staff.holds import FAIL_CLOSED_HOLD_ID, Hold, HoldsList
from staff.standards_registry import estimate_tokens

REPO = "D-sorganization/Runner_Dashboard"
SHORT = "Runner_Dashboard"


def _item(number: int, title: str, *, labels: list[str] | None = None, body: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": "open",
        "labels": [{"name": name} for name in (labels or [])],
        **extra,
    }


def _loader(issues: list[dict[str, Any]], *, calls: list[int] | None = None) -> Callable[[], list[dict[str, Any]]]:
    def load() -> list[dict[str, Any]]:
        if calls is not None:
            calls.append(1)
        return issues

    return load


@pytest.fixture(autouse=True)
def _clean() -> None:
    related_issues.reset()
    issue_list_cache.reset_related()
    yield
    related_issues.reset()
    issue_list_cache.reset_related()


@pytest.mark.unit
def test_ten_concurrent_lookups_make_at_most_one_upstream_call() -> None:
    calls: list[int] = []
    issues = [_item(2, "backend/x.py follow-up")]
    loader = _loader(issues, calls=calls)
    barrier = threading.Barrier(10)
    results: list[related_issues.RelatedBlock] = []

    def run(index: int) -> None:
        barrier.wait()
        results.append(
            related_issues.lookup(
                repo_full=REPO,
                assigned=1,
                session=f"s{index}",
                changed_paths=["backend/x.py"],
                loader=loader,
                budget_seconds=2.0,
            )
        )

    threads = [threading.Thread(target=run, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 10
    assert len(calls) == 1


@pytest.mark.unit
def test_output_stays_within_five_items_and_250_tokens() -> None:
    issues = [_item(n, f"backend/x.py overlap {'x' * 120}") for n in range(2, 15)]
    block = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="s",
        changed_paths=["backend/x.py"],
        loader=_loader(issues),
    )

    assert len(block.items) <= related_issues.MAX_ITEMS == 5
    assert estimate_tokens(block.text) <= related_issues.MAX_TOKENS == 250


@pytest.mark.unit
def test_held_item_matching_a_path_renders_direction_only_without_body() -> None:
    issues = [
        _item(7, "backend/x.py refactor", labels=["do-not-merge"], body="SECRET BODY TEXT"),
    ]
    block = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="s",
        changed_paths=["backend/x.py"],
        loader=_loader(issues),
    )

    assert "DIRECTION ONLY" in block.text
    assert "#7 backend/x.py refactor" in block.text
    assert "not your task; do not edit, close, or reference in commits (do-not-merge)" in block.text
    assert "SECRET BODY TEXT" not in block.text


@pytest.mark.unit
def test_unreadable_holds_emit_zero_candidates(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAFF_HOLDS_FILE", str(tmp_path / "holds.json"))
    HoldsList().replace(
        [
            Hold(
                id=FAIL_CLOSED_HOLD_ID,
                text="holds could not be read",
                applies_to=["*"],
                active=True,
                kind="schedule",
            ).to_dict()
        ]
    )

    block = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="s",
        changed_paths=["backend/x.py"],
        loader=_loader([_item(2, "backend/x.py overlap")]),
    )

    assert block.items == ()
    assert "holds unavailable, stay on assigned issue" in block.text


@pytest.mark.unit
def test_cold_miss_past_the_budget_omits_the_block() -> None:
    def slow() -> list[dict[str, Any]]:
        time.sleep(0.6)
        return [_item(2, "backend/x.py overlap")]

    block = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="s",
        changed_paths=["backend/x.py"],
        loader=slow,
        budget_seconds=0.5,
    )

    assert block.text == ""
    assert block.items == ()


@pytest.mark.unit
def test_only_the_assigned_issue_is_marked_as_the_task() -> None:
    issues = [
        _item(1, "the assigned issue"),
        _item(2, "backend/x.py overlap"),
        _item(3, "another backend/x.py overlap"),
    ]
    block = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="s",
        changed_paths=["backend/x.py"],
        loader=_loader(issues),
    )

    assert block.text.count("Assigned:") == 1
    assert block.text.startswith("Assigned: #1.")
    assert "#1 the assigned issue" not in block.text


@pytest.mark.unit
def test_second_lookup_in_the_same_session_returns_only_the_header() -> None:
    loader = _loader([_item(2, "backend/x.py overlap")])
    first = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="same-session",
        changed_paths=["backend/x.py"],
        loader=loader,
        out_of_scope=True,
    )
    second = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="same-session",
        changed_paths=["backend/x.py"],
        loader=loader,
        out_of_scope=True,
    )

    assert first.text.startswith(
        "Assigned: #1. New path outside the original scope. Confirm it is required for #1 or revert."
    )
    assert second.text == "Assigned: #1."
    assert second.items == ()


@pytest.mark.unit
def test_active_pr_matching_a_path_names_the_overlap() -> None:
    issues = [_item(9, "fix backend/x.py", body="touches backend/x.py", pull_request={"url": "u"})]
    block = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="s",
        changed_paths=["backend/x.py"],
        loader=_loader(issues),
    )

    assert "#9 (open PR) touches backend/x.py. Do not duplicate; note the overlap in your PR body." in block.text


@pytest.mark.unit
def test_reviewer_view_prepends_the_reference_only_line() -> None:
    block = related_issues.lookup(
        repo_full=REPO,
        assigned=1,
        session="s",
        changed_paths=["backend/x.py"],
        reviewer=True,
        loader=_loader([_item(2, "backend/x.py overlap")]),
    )

    assert block.text.splitlines()[0] == related_issues.REVIEWER_PREPEND
    assert block.text.splitlines()[1].startswith("Assigned: #1.")
