"""RD #5668: the planner must not re-plan an arm the arm guard will refuse.

Gasification_Model#6454 replay: d-sorgclaudeagent dequeued the unchanged head; another
account's later PASS must not supersede it (#4972), or the guard refuses and 47 runs go red.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from coordination.merge_shepherd import PRCandidate, requeue_suppression
from coordination.merge_shepherd_exact_head import HeadReviewPass
from coordination.merge_shepherd_pass import node_to_candidate, plan_repo_pass
from coordination.merge_shepherd_requeue import evidence_from_node, pass_answers_named_dequeues

REPO = "D-sorganization/Gasification_Model"
PR = 6454
HEAD = "33dcfd8a5deef3b0ff33e077373787f8459bd6f1"  # pragma: allowlist secret
HEAD_AT, DEQUEUED_AT = "2026-12-31T13:04:36Z", "2026-12-31T16:32:51Z"
PASS_AT, EARLIER_PASS_AT = "2026-12-31T23:25:57Z", "2026-12-31T16:00:00Z"
NOW = datetime(2027, 1, 1, 17, 0, tzinfo=UTC)
CLAUDE, GENERAL, GEMINI = "d-sorgclaudeagent", "d-sorggeneralagent", "d-sorggeminiagent"


def _comment(at: str = PASS_AT, login: str = GEMINI) -> dict[str, Any]:
    body = "## Independent Exact-Head Acceptance Review (`dwight-gem-0h` / `gemini-4-neon-high`)\n"
    body += f"Verdict: PASS @{HEAD}\nModel: google/gemini-4-neon-high\n"
    return {"id": "c1", "createdAt": at, "author": {"login": login}, "body": body}


def _node(*, actor: str = CLAUDE, reason: str = "manual", pass_at: str = PASS_AT) -> dict[str, Any]:
    """Production GraphQL open-PR node shape for the #6454 replay."""
    commit = {
        "oid": HEAD,
        "committedDate": HEAD_AT,
        "statusCheckRollup": {"state": "SUCCESS"},
        "author": {"user": {"login": "codex-author"}},
        "messageBody": "",
    }
    timeline = {"createdAt": DEQUEUED_AT, "reason": reason, "actor": {"login": actor} if actor else None}
    comments = {"totalCount": 1, "pageInfo": {"hasPreviousPage": False, "hasNextPage": False, "startCursor": None}}
    return {
        "number": PR, "title": "docs: pressure drop validity range", "isDraft": False,
        "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "",
        "headRefOid": HEAD, "additions": 12, "deletions": 3,
        "commits": {"nodes": [{"commit": commit}]}, "labels": {"nodes": []},
        "files": {"pageInfo": {"hasNextPage": False}, "nodes": [{"path": "docs/development/x.md"}]},
        "timelineItems": {"pageInfo": {"hasPreviousPage": False, "hasNextPage": False}, "nodes": [timeline]},
        "comments": {**comments, "nodes": [_comment(at=pass_at)]},
        "reviews": {"totalCount": 0, "pageInfo": {"hasPreviousPage": False, "hasNextPage": False}, "nodes": []},
    }


def _pass(at: str = PASS_AT, login: str = GEMINI) -> HeadReviewPass:
    return HeadReviewPass(pr=PR, head_sha=HEAD, verdict="approve", recorded_at=at, reviewer_login=login,
                          reviewer_model="gemini-4-neon-high")


def _plan(node: dict[str, Any], passes: tuple[HeadReviewPass, ...]) -> tuple[list[Any], list[dict[str, Any]]]:
    actions, skips, _ = plan_repo_pass(REPO, [node], skip_list=frozenset(), holds=(), armed_count=0, queue_depth=0,
                                       live=True, review_passes=passes, now=NOW)
    return actions, skips


@pytest.mark.parametrize(
    ("actor", "reason", "pass_at", "pass_login", "armed"),
    [
        (CLAUDE, "manual", PASS_AT, GEMINI, False),  # #6454: another account's later PASS answers nothing
        (GEMINI, "manual", PASS_AT, GEMINI, True),  # dequeuer's own later PASS releases it
        (f"{GEMINI}[bot]", "manual", PASS_AT, GEMINI, True),  # REST [bot] suffix names the same account
        (GEMINI, "manual", EARLIER_PASS_AT, GEMINI, False),  # own PASS predating the dequeue answers nothing
        (CLAUDE, "", PASS_AT, GEMINI, False),  # blank reason is unattributed: no PASS answers it
        (CLAUDE, "manual", PASS_AT, None, False),  # comment-surface PASS alone answers nothing either
    ],
)
def test_planner_matches_guard_named_dequeue_rule(
    actor: str, reason: str, pass_at: str, pass_login: str | None, armed: bool
) -> None:
    passes = () if pass_login is None else (_pass(at=pass_at, login=pass_login),)
    actions, skips = _plan(_node(actor=actor, reason=reason, pass_at=pass_at), passes)
    assert [action.pr_number for action in actions] == ([PR] if armed else [])
    assert any(row["pr"] == PR and row["reason"] == "manual_dequeue" for row in skips) is not armed


@pytest.mark.parametrize(
    ("removals", "passes", "expected"),
    [
        ([(DEQUEUED_AT, "manual", CLAUDE)], [(CLAUDE, PASS_AT)], True),
        ([(DEQUEUED_AT, "manual", CLAUDE)], [(GENERAL, PASS_AT)], False),
        ([(DEQUEUED_AT, "manual", CLAUDE)], [(CLAUDE, EARLIER_PASS_AT)], False),
        ([(DEQUEUED_AT, "", CLAUDE)], [(CLAUDE, PASS_AT)], False),
        ([(DEQUEUED_AT, "manual", "")], [(CLAUDE, PASS_AT)], True),
        ([(DEQUEUED_AT, "merged", CLAUDE)], [(GENERAL, PASS_AT)], True),
        ([(DEQUEUED_AT, "MANUAL", "D-SorgClaudeAgent[bot]")], [("d-sorgclaudeagent", PASS_AT)], True),
        ([(DEQUEUED_AT, "manual", CLAUDE)], [("", PASS_AT)], True),
    ],
)
def test_pass_answers_named_dequeues_rule(removals: Any, passes: Any, expected: bool) -> None:
    assert pass_answers_named_dequeues(removals, passes) is expected


@pytest.mark.parametrize(
    ("removals", "passes", "error"),
    [
        ([("not-a-stamp", "manual", CLAUDE)], [(CLAUDE, PASS_AT)], ValueError),
        ([(DEQUEUED_AT, 7, CLAUDE)], [(CLAUDE, PASS_AT)], TypeError),
        ([(DEQUEUED_AT, "manual", 7)], [(CLAUDE, PASS_AT)], TypeError),
        ([(DEQUEUED_AT, "manual", CLAUDE)], [(CLAUDE, None)], TypeError),
        ([(DEQUEUED_AT, "manual", CLAUDE)], [("too", "short", "row")], TypeError),
        ([(DEQUEUED_AT, "manual", CLAUDE)], [(CLAUDE, "not-a-stamp")], ValueError),
        ("rows", [], TypeError),
        ([], "passes", TypeError),
    ],
)
def test_pass_answers_named_dequeues_validates_contract(removals: Any, passes: Any, error: type[Exception]) -> None:
    with pytest.raises(error):
        pass_answers_named_dequeues(removals, passes)


def test_evidence_and_candidate_carry_the_qualified_actor_evidence() -> None:
    assert evidence_from_node(_node())["queue_removal_actors"] == ((DEQUEUED_AT, "manual", CLAUDE),)
    rest_node = _node()
    rest_node["timelineItems"]["nodes"][0]["actor"] = f"{CLAUDE}[bot]"
    assert evidence_from_node(rest_node)["queue_removal_actors"] == ((DEQUEUED_AT, "manual", f"{CLAUDE}[bot]"),)
    candidate = node_to_candidate(REPO, _node(), is_drained=False, head_sha=HEAD, review_passes=(_pass(),), now=NOW)
    assert candidate.superseding_pass_at == "" and requeue_suppression(candidate) == "manual_dequeue"
    legacy = PRCandidate(repo=REPO, pr_number=PR, head_sha=HEAD, head_committed_at=HEAD_AT,
                         queue_removals=((DEQUEUED_AT, "manual"),), review_passes=(_pass(),), now=NOW)
    assert legacy.superseding_pass_at is None and requeue_suppression(legacy) == ""
    bad = PRCandidate(repo=REPO, pr_number=PR, head_sha=HEAD, head_committed_at=HEAD_AT,
                      queue_removals=((DEQUEUED_AT, "manual"),), superseding_pass_at=123)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        requeue_suppression(bad)
