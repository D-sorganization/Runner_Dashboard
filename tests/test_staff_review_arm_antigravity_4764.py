"""review-arm recognises Antigravity Desktop authors instead of escalating them (Refs #4764)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from staff.review_arm.github_source import GitHubSource
from staff.review_arm.hub_port import CHECKS_QUERY, RDHubPort
from staff.review_arm.ledger import Ledger
from staff.review_arm.policy import Candidate, decide
from staff.review_arm.settings import Settings

HEAD = "a" * 40
GREEN = [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True}]


def candidate(**kwargs: Any) -> Candidate:
    return replace(
        Candidate(
            "UpstreamDrift",
            16032,
            HEAD,
            author_provider="antigravity",
            checks_green=True,
            checks_head=HEAD,
            holds_available=True,
        ),
        **kwargs,
    )


def test_antigravity_author_is_reviewed_not_escalated() -> None:
    decision = decide(candidate())
    assert decision.action == "review"
    assert decision.reason == "independent_reviewer"
    assert decision.provider in {"codex", "claude"}


def test_antigravity_author_without_a_cross_family_provider_still_escalates() -> None:
    decision = decide(candidate(providers=("antigravity", "gemini")))
    assert decision.action == "escalate"
    assert decision.reason == "no_independent_reviewer"


@pytest.mark.parametrize("author_provider", ["", "unknown", "gemini-desktop"])
def test_unrecognised_author_still_escalates_unknown_author(author_provider: str) -> None:
    decision = decide(candidate(author_provider=author_provider))
    assert (decision.action, decision.reason, decision.provider) == ("escalate", "unknown_author", "")


def test_antigravity_author_keeps_every_reject_precedence() -> None:
    assert decide(candidate(blocked=True, approved=True)).reason == "blocked_head"
    assert decide(candidate(approved=True, checks_green=False)).action == "skip"
    assert decide(candidate(approved=True, labels=("do-not-merge",))).reason == "hold_label"


def test_candidate_carries_the_pr_author_login() -> None:
    assert candidate(author_login="d-sorggeminiagent[bot]").author_login == "d-sorggeminiagent[bot]"
    assert Candidate("UpstreamDrift", 1, HEAD).author_login == ""


class _Store:
    def list_runs_for_target(self, **_kw: Any) -> list[Any]:
        return []


def _snapshot_node(number: int, login: str) -> dict[str, Any]:
    return {
        "number": number,
        "headRefOid": HEAD,
        "title": "fix",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "author": {"login": login},
        "labels": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "autoMergeRequest": None,
        "mergeQueueEntry": None,
    }


def test_snapshot_author_login_reaches_the_candidate() -> None:
    data = {
        "repository": {
            "pullRequests": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [_snapshot_node(16032, "d-sorggeminiagent[bot]")],
            }
        }
    }
    source = GitHubSource(
        context=lambda c: c,
        confirm=lambda c: c,
        query=lambda owner, repo, after: data,
    )
    assert [c.author_login for c in source.list_open("UpstreamDrift")] == ["d-sorggeminiagent[bot]"]


def test_confirm_asks_detection_with_the_author_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import review

    seen: dict[str, Any] = {}

    def fake_detect(
        repo: str,
        pr: int,
        branch: str = "",
        store: Any = None,
        gh_probe: Any = None,
        author_login: str = "",
    ) -> str | None:
        seen["author_login"] = author_login
        return "antigravity" if author_login == "d-sorggeminiagent[bot]" else None

    monkeypatch.setattr(review, "detect_author_provider", fake_detect)
    settings = Settings(enabled=True, repos=("UpstreamDrift",), ledger_path=tmp_path / "l.sqlite3")
    loop = asyncio.new_event_loop()
    hub = RDHubPort(
        settings=settings,
        ledger=Ledger(settings.ledger_path),
        loop=loop,
        store=_Store(),
        notify=lambda *_a: None,
    )

    def fake_graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        assert query == CHECKS_QUERY
        contexts = {"pageInfo": {"hasNextPage": False}, "nodes": GREEN}
        commit = {"oid": HEAD, "statusCheckRollup": {"contexts": contexts}}
        return {"repository": {"pullRequest": {"commits": {"nodes": [{"commit": commit}]}}}}

    hub.graphql = fake_graphql  # type: ignore[method-assign]
    try:
        confirmed = hub._confirm(candidate(author_provider="", author_login="d-sorggeminiagent[bot]"))
    finally:
        loop.close()

    assert seen["author_login"] == "d-sorggeminiagent[bot]"
    assert confirmed.author_provider == "antigravity"
