"""Regression tests for #4772: slim paged snapshot, per-repo isolation, dispatch cap.

Guards the UpstreamDrift HTTP 502/504 truncation class (the heavy
``OPEN_PRS_QUERY`` reuse) and the AD#5918 incomplete-comment-history class,
per Operations Expert Panel ``th_efccef9d6ffa`` Round 2 consensus.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import Mock

import gh_client
import pytest
from staff.review_arm.github_source import MAX_PAGES, PR_PAGE_QUERY, GitHubSource
from staff.review_arm.intake import Backoff, Intake
from staff.review_arm.policy import Candidate
from staff.review_arm.service import ReviewArmService
from staff.review_arm.settings import Settings

HEAD = "a" * 40


def _node(number: int, **overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "number": number,
        "headRefOid": HEAD,
        "title": f"fix: item {number}",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "author": {"login": "d-sorgcodexagent[bot]"},
        "labels": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "autoMergeRequest": None,
        "mergeQueueEntry": None,
    }
    node.update(overrides)
    return node


def _page(nodes: list[dict[str, Any]], has_next: bool, cursor: str | None = None) -> dict[str, Any]:
    info = {"hasNextPage": has_next, "endCursor": cursor}
    return {"repository": {"pullRequests": {"pageInfo": info, "nodes": nodes}}}


def _candidate(repo: str = "Runner_Dashboard", pr: int = 42, **kwargs: Any) -> Candidate:
    base = Candidate(
        repo,
        pr,
        HEAD,
        author_provider="cursor-agent",
        checks_green=True,
        checks_head=HEAD,
        holds_available=True,
    )
    return replace(base, **kwargs)


# ── Scope 1: slim first: 25 paginated snapshot ──


def test_snapshot_query_is_slim_first_25_and_cursor_paginated() -> None:
    assert "first: 25" in PR_PAGE_QUERY
    assert "endCursor" in PR_PAGE_QUERY
    for heavy in ("comments(", "reviews(", "commits(", "timelineItems", "statusCheckRollup", "files(", "mergeQueue {"):
        assert heavy not in PR_PAGE_QUERY, f"{heavy} must not ride on the bulk snapshot"


def test_list_open_traverses_cursor_pages() -> None:
    page1 = _page([_node(n) for n in range(1, 26)], has_next=True, cursor="c1")
    page2 = _page([_node(n) for n in range(26, 36)], has_next=False)
    query = Mock(side_effect=[page1, page2])
    source = GitHubSource(context=lambda c: c, confirm=lambda c: c, query=query)
    found = list(source.list_open("UpstreamDrift"))
    assert [c.pr for c in found] == list(range(1, 36))
    assert [call.args for call in query.call_args_list] == [
        ("D-sorganization", "UpstreamDrift", None),
        ("D-sorganization", "UpstreamDrift", "c1"),
    ]


def test_backlog_above_100_prs_no_longer_raises_the_cliff() -> None:
    """The old snapshot raised OSError past 100 open PRs; paging must collect them all."""
    pages = [
        _page(
            [_node(n) for n in range(page * 25 + 1, page * 25 + 26)],
            has_next=page < 4,
            cursor=f"c{page}",
        )
        for page in range(5)
    ]
    query = Mock(side_effect=pages)
    source = GitHubSource(context=lambda c: c, confirm=lambda c: c, query=query)
    found = list(source.list_open("UpstreamDrift"))
    assert len(found) == 125


def test_page_cap_exceeded_fails_closed_without_yielding_pages() -> None:
    query = Mock(return_value=_page([_node(1)], has_next=True, cursor="loop"))
    source = GitHubSource(context=lambda c: c, confirm=lambda c: c, query=query)
    collected: list[Candidate] = []
    with pytest.raises(OSError, match="pages"):
        for candidate in source.list_open("UpstreamDrift"):
            collected.append(candidate)
    assert collected == []
    assert query.call_count == MAX_PAGES


def test_lost_cursor_fails_closed() -> None:
    query = Mock(return_value=_page([_node(1)], has_next=True, cursor=None))
    source = GitHubSource(context=lambda c: c, confirm=lambda c: c, query=query)
    with pytest.raises(OSError, match="cursor"):
        list(source.list_open("UpstreamDrift"))


def test_partial_page_walk_never_looks_like_a_complete_repo() -> None:
    query = Mock(side_effect=[_page([_node(n) for n in (1, 2)], has_next=True, cursor="c1"), OSError("page 2 failed")])
    source = GitHubSource(context=lambda c: c, confirm=lambda c: c, query=query)
    collected: list[Candidate] = []
    with pytest.raises(OSError):
        for candidate in source.list_open("UpstreamDrift"):
            collected.append(candidate)
    assert collected == []


def test_truncated_comment_history_marks_holds_unavailable() -> None:
    """AD#5918: a verdict marker may live in a page the snapshot did not carry."""
    node = _node(
        42,
        comments={"pageInfo": {"hasNextPage": False, "hasPreviousPage": True}, "nodes": [{"body": "note"}]},
    )
    query = Mock(return_value=_page([node], has_next=False))
    context = lambda c: replace(c, holds_available=True)  # noqa: E731
    source = GitHubSource(context=context, confirm=lambda c: c, query=query)
    found = list(source.list_open("Runner_Dashboard"))
    assert found[0].holds_available is False


def test_complete_comment_history_keeps_holds_available() -> None:
    node = _node(42, comments={"pageInfo": {"hasNextPage": False, "hasPreviousPage": False}, "nodes": []})
    query = Mock(return_value=_page([node], has_next=False))
    source = GitHubSource(context=lambda c: replace(c, holds_available=True), confirm=lambda c: c, query=query)
    assert list(source.list_open("Runner_Dashboard"))[0].holds_available is True


# ── Scope 2: per-repo error isolation with bounded 502..504 retry ──


class _ScriptedSource:
    """list_open outcomes per repo: candidates, an exception, or a factory over attempts."""

    def __init__(self, script: dict[str, Any]) -> None:
        self._script = script
        self.calls: list[str] = []

    def list_open(self, repo: str) -> Any:
        self.calls.append(repo)
        outcome = self._script[repo]
        if callable(outcome):
            return outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return list(outcome)

    def confirm(self, candidate: Candidate) -> Candidate:
        return candidate


def _intake(script: dict[str, Any], *, sleep: Any = None, **kwargs: Any) -> Intake:
    repos = tuple(script)
    return Intake(
        _ScriptedSource(script),
        repos=repos,
        sleep=sleep or (lambda _seconds: None),
        **kwargs,
    )


def test_transient_502_retries_then_recovers() -> None:
    slept: list[float] = []
    state = {"tries": 0}

    def flaky() -> list[Candidate]:
        state["tries"] += 1
        if state["tries"] == 1:
            raise gh_client.GhServerError(502, "graphql", "Bad Gateway")
        return [_candidate("UpstreamDrift", 7)]

    script = {"UpstreamDrift": flaky, "Runner_Dashboard": [_candidate()]}
    found = list(_intake(script, sleep=slept.append).candidates())
    assert {c.pr for c in found} == {7, 42}
    assert state["tries"] == 2
    assert slept and max(slept) <= 2.0


def test_transient_exhaustion_skips_only_that_repo() -> None:
    script = {
        "UpstreamDrift": gh_client.GhClientError(
            "GitHub API server error after 3 attempts: graphql", kind="server_error", attempts=3, last_status=504
        ),
        "Tools": [_candidate("Tools", 9)],
    }
    found = list(_intake(script).candidates())
    assert [c.repo for c in found] == ["Tools"]


def test_transient_repos_are_attempted_within_the_bound() -> None:
    state = {"tries": 0}

    def always_503() -> list[Candidate]:
        state["tries"] += 1
        raise gh_client.GhServerError(503, "graphql", "upstream unavailable")

    script = {"UpstreamDrift": always_503, "Runner_Dashboard": [_candidate()]}
    found = list(_intake(script, retry_attempts=2).candidates())
    assert state["tries"] == 2
    assert [c.repo for c in found] == ["Runner_Dashboard"]


def test_non_transient_error_is_not_retried_but_is_isolated() -> None:
    state = {"tries": 0}

    def broken() -> list[Candidate]:
        state["tries"] += 1
        raise OSError("GitHub snapshot has no data")

    script = {"UpstreamDrift": broken, "Tools": [_candidate("Tools", 9)]}
    found = list(_intake(script).candidates())
    assert state["tries"] == 1
    assert [c.pr for c in found] == [9]


def test_partial_repo_snapshot_fails_closed_for_that_repo() -> None:
    def half_walk() -> Any:
        yield _candidate("UpstreamDrift", 7)
        raise OSError("page walk failed")

    script = {"UpstreamDrift": half_walk, "Tools": [_candidate("Tools", 9)]}
    found = list(_intake(script).candidates())
    assert [c.repo for c in found] == ["Tools"]


def test_rate_limit_backoff_still_stops_the_whole_cycle() -> None:
    script = {"Runner_Dashboard": Backoff("retry later"), "Tools": [_candidate("Tools", 9)]}
    with pytest.raises(Backoff):
        list(_intake(script).candidates())


# ── Scope 3: max_dispatch raised 5 -> 12, reverted to 5 until Item A >=8/12 green (RD #4809) ──


def test_settings_default_max_dispatch_is_5() -> None:
    assert Settings().max_dispatch == 5
    assert Settings.from_env({}, machine="hub-a").max_dispatch == 5
    assert Settings.from_env({"RD_REVIEW_ARM_MAX_DISPATCH": "7"}, machine="hub-a").max_dispatch == 7


def test_service_default_cap_dispatches_twelve_and_defers_the_rest() -> None:
    port = Mock()
    port.candidates.return_value = [_candidate(pr=pr) for pr in range(1001, 1014)]
    port.refresh.side_effect = lambda c: c
    service = ReviewArmService(port, enabled=True, dry_run=False)
    service.cycle()
    assert port.dispatch.call_count == 12
    assert service.status()["counts"]["dispatch_cap_defer"] == 1
