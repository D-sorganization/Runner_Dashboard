"""Offline replay: shepherd must not requeue UD #15555-style deterministic failures."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in ("backend", "scripts"):
    if str(_REPO_ROOT / _sub) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT / _sub))

import merge_shepherd_pass as msp  # noqa: E402
from coordination.merge_shepherd import IneligibleReason, ShepherdAction, evaluate_pr_shepherd_eligibility  # noqa: E402
from coordination.merge_shepherd_exact_head import HeadReviewPass  # noqa: E402
from coordination.merge_shepherd_pass import (  # noqa: E402
    CHECK_RUNS_PAGE_QUERY,
    CHECK_SUITES_PAGE_QUERY,
    GRAPHQL_NODE_LIMIT,
    OPEN_PRS_QUERY,
    REMOVAL_CHECKS_QUERY,
    enrich_open_pr_nodes,
    graphql_connection_node_count,
    graphql_nodes,
    node_to_candidate,
    plan_repo_disarms,
    plan_repo_pass,
)
from coordination.merge_shepherd_requeue import (  # noqa: E402
    MAX_CHECK_RUN_PAGES,
    append_check_run_page,
    append_check_suite_page,
    evidence_from_node,
)

from tests.unit.test_merge_shepherd_pass import _open_pr_node, _review_pass  # noqa: E402

REPO = "D-sorganization/UpstreamDrift"
FAILING_PR = 15555
CONTROL_PR = 15556
HEAD = "a" * 40
CONTROL_HEAD = "b" * 40
HEAD_AT = "2026-11-24T21:50:00Z"
SIGNATURE = "stale-generated-typescript+hash-seed"
RUN_IDS = (45496778157, 45502515157, 45502515158, 45502515159)
#: An approve recorded before the 23:07:31Z dequeue. One recorded after it is its own
#: release (#4831), so the retry-authorization cases below need this older stamp.
PASS_BEFORE_DEQUEUE = "2026-11-24T22:00:00Z"


def _removal(at: str, reason: str) -> dict[str, str]:
    return {"createdAt": at, "reason": reason}


def _check(name: str, conclusion: str = "FAILURE", *, title: str = "", summary: str = "") -> dict[str, str]:
    return {"name": name, "conclusion": conclusion, "title": title, "summary": summary}


def _removal_with_checks(
    at: str,
    reason: str,
    checks: list[dict[str, str]],
    *,
    event: str = "merge_group",
    run_id: int = 1,
) -> dict[str, object]:
    """One queue removal in the shape ``OPEN_PRS_QUERY`` returns."""
    return {
        "createdAt": at,
        "reason": reason,
        "beforeCommit": {
            "oid": "m" * 40,
            "checkSuites": {
                "nodes": [
                    {
                        "conclusion": "FAILURE",
                        "workflowRun": {"event": event, "databaseId": run_id},
                        "checkRuns": {"nodes": checks},
                    }
                ]
            },
        },
    }


def _run(
    run_id: int, *, classification: str = "deterministic", signature: str = SIGNATURE, head: str = HEAD
) -> dict[str, object]:
    return {
        "headOid": head,
        "databaseId": run_id,
        "conclusion": "failure",
        "classification": classification,
        "signature": signature,
    }


def _with_head(node: dict, head: str, committed_at: str) -> dict:
    node["headRefOid"] = head
    node["commits"]["nodes"][0]["commit"]["committedDate"] = committed_at
    return node


def _ud_15555_node() -> dict:
    """Armed PR ejected on one head, then manually dequeued, with an unarmed note."""
    node = _with_head(_open_pr_node(FAILING_PR, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": "2026-11-24T21:40:00Z"}
    signature_checks = [
        _check("stale generated typescript"),
        _check("hash-seed determinism"),
    ]
    node["timelineItems"] = {
        "nodes": [
            _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", signature_checks, run_id=RUN_IDS[0]),
            _removal_with_checks("2026-11-24T22:28:00Z", "CI_FAILURE", signature_checks, run_id=RUN_IDS[1]),
            _removal_with_checks("2026-11-24T22:51:00Z", "CI_FAILURE", signature_checks, run_id=RUN_IDS[2]),
            _removal_with_checks("2026-11-24T23:03:40Z", "CI_FAILURE", signature_checks, run_id=RUN_IDS[3]),
            _removal("2026-11-24T23:07:31Z", "MANUAL"),
        ]
    }
    node["comments"] = {
        "nodes": [
            {
                "createdAt": "2026-11-24T23:10:36Z",
                "author": {"login": "dieterolson"},
                "body": "owner-directed unarmed note; do not requeue this head",
            }
        ]
    }
    return node


def _control_node() -> dict:
    return _with_head(_open_pr_node(CONTROL_PR, paths=["docs/readme.md"]), CONTROL_HEAD, HEAD_AT)


def _plan_passes(nodes: list[dict], pass_at: str) -> list[HeadReviewPass]:
    if not pass_at:
        return [_review_pass(node["number"], node["headRefOid"]) for node in nodes]
    return [
        HeadReviewPass(
            pr=int(node["number"]),
            head_sha=str(node["headRefOid"]),
            verdict="approve",
            recorded_at=pass_at,
        )
        for node in nodes
    ]


def _plan(nodes: list[dict], *, pass_at: str = "") -> tuple[list, list]:
    """Plan arms and disarms. ``pass_at`` ages the approve to that stamp instead of now."""
    passes = _plan_passes(nodes, pass_at)
    arms, _, backoff = plan_repo_pass(
        REPO,
        nodes,
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=passes,
    )
    assert backoff is False
    disarms = plan_repo_disarms(
        REPO,
        nodes,
        skip_list=frozenset(),
        holds=(),
        live=False,
        review_passes=passes,
    )
    return arms, disarms


def test_ud_15555_replay_suppresses_requeue_and_still_arms_the_clean_control() -> None:
    arms, disarms = _plan([_ud_15555_node(), _control_node()])
    armed = {action.pr_number for action in arms}
    disarmed = {action.pr_number: action.detail for action in disarms}
    assert FAILING_PR not in armed
    assert CONTROL_PR in armed
    assert CONTROL_PR not in disarmed
    assert disarmed[FAILING_PR] in {"deterministic_merge_group", "manual_dequeue"}


def test_ci_failures_without_check_evidence_fail_closed_as_unknown() -> None:
    """#5271: a CI_FAILURE bounce with no merge-group checks is unknown, never retried."""
    node = _with_head(_open_pr_node(72, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["timelineItems"] = {
        "nodes": [
            _removal("2026-11-24T22:05:00Z", "CI_FAILURE"),
            _removal("2026-11-24T22:40:00Z", "CI_FAILURE"),
        ]
    }
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["unknown_merge_group"]


def test_production_query_shape_suppresses_repeated_deterministic_checks() -> None:
    node = _with_head(_open_pr_node(FAILING_PR, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    signature_checks = [
        _check("stale generated typescript"),
        _check("hash-seed determinism"),
    ]
    node["timelineItems"] = {
        "nodes": [
            _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", signature_checks, run_id=RUN_IDS[0]),
            _removal_with_checks("2026-11-24T22:40:00Z", "CI_FAILURE", signature_checks, run_id=RUN_IDS[1]),
        ]
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.SKIP
    assert decision.reason == IneligibleReason.DETERMINISTIC_REQUEUE
    assert decision.detail == "deterministic_merge_group"
    assert ("deterministic", "hash-seed determinism+stale generated typescript") in {
        (kind, signature) for _, kind, signature, *_ in candidate.merge_group_failures
    }


def test_pull_request_checks_on_the_queue_commit_are_not_merge_group_evidence() -> None:
    """A removal whose suites are all pull_request-triggered carries no merge-group evidence.

    So its bounce is unknown, not an all-green retry (#5271).
    """
    node = _with_head(_open_pr_node(74, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    checks = [_check("unit tests")]
    node["timelineItems"] = {
        "nodes": [
            _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", checks, event="pull_request", run_id=1),
            _removal_with_checks("2026-11-24T22:40:00Z", "CI_FAILURE", checks, event="pull_request", run_id=2),
        ]
    }
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["unknown_merge_group"]


def test_a_second_transient_merge_group_removal_is_capped() -> None:
    """#5271: one same-head retry is allowed; a second removal of that head is not."""
    node = _with_head(_open_pr_node(75, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    checks = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    node["timelineItems"] = {
        "nodes": [
            _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", checks, run_id=11),
            _removal_with_checks("2026-11-24T22:40:00Z", "CI_FAILURE", checks, run_id=12),
        ]
    }
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["same_head_retry_cap"]


def test_the_open_pr_query_fetches_merge_group_check_runs() -> None:
    """The 100-PR snapshot must not nest check runs; one PR query carries them."""
    assert "beforeCommit" in OPEN_PRS_QUERY
    assert "timelineItems(last: 20" in OPEN_PRS_QUERY
    assert "checkSuites" not in OPEN_PRS_QUERY
    assert "checkRuns" not in OPEN_PRS_QUERY
    assert graphql_connection_node_count(OPEN_PRS_QUERY) <= GRAPHQL_NODE_LIMIT
    nested = (
        "pullRequests(first: 100) { timelineItems(last: 100) { "
        "checkSuites(first: 20) { checkRuns(first: 20) { name } } } }"
    )
    assert graphql_connection_node_count(nested) == 4_210_100
    assert "checkSuites(first: 20)" in REMOVAL_CHECKS_QUERY
    assert "checkRuns(first: 20)" in REMOVAL_CHECKS_QUERY
    assert "workflowRun" in REMOVAL_CHECKS_QUERY
    assert "endCursor" in REMOVAL_CHECKS_QUERY
    assert graphql_connection_node_count(REMOVAL_CHECKS_QUERY) <= GRAPHQL_NODE_LIMIT
    assert graphql_connection_node_count(CHECK_SUITES_PAGE_QUERY) <= GRAPHQL_NODE_LIMIT
    comments = OPEN_PRS_QUERY.split("comments(last: 10)", 1)[1].split("author { login }", 1)[0]
    assert "pageInfo" in comments and "hasPreviousPage" in comments


def test_repeated_deterministic_failures_block_a_fresh_arm() -> None:
    node = _with_head(_open_pr_node(FAILING_PR, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["mergeGroupRuns"] = [_run(RUN_IDS[0]), _run(RUN_IDS[1])]
    arms, disarms = _plan([node])
    assert arms == []
    assert disarms == []


def test_repeated_transient_infrastructure_ejections_are_capped() -> None:
    """The transient retry budget spans timeline removals and merge-group runs.

    The removals carry the transient evidence; a bare CI_TIMEOUT is unknown and
    fails closed before the cap (#5271).
    """
    node = _with_head(_open_pr_node(70, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    checks = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    node["timelineItems"] = {
        "nodes": [
            _removal_with_checks("2026-11-24T22:05:00Z", "CI_TIMEOUT", checks, run_id=1),
            _removal_with_checks("2026-11-24T22:40:00Z", "CI_TIMEOUT", checks, run_id=2),
        ]
    }
    node["mergeGroupRuns"] = [
        _run(1, classification="transient", signature="runner-offline"),
        _run(2, classification="transient", signature="runner-offline"),
    ]
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["same_head_retry_cap"]


def test_manual_dequeue_suppresses_until_retry_is_authorized() -> None:
    node = _with_head(_open_pr_node(71, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["timelineItems"] = {"nodes": [_removal("2026-11-24T23:07:31Z", "MANUAL")]}
    node["comments"] = {
        "nodes": [
            {
                "createdAt": "2026-11-24T23:10:36Z",
                "author": {"login": "dieterolson"},
                "body": "owner-directed unarmed note",
            }
        ]
    }
    _, suppressed = _plan([node], pass_at=PASS_BEFORE_DEQUEUE)
    assert [action.pr_number for action in suppressed] == [71]
    assert suppressed[0].detail == "manual_dequeue"

    node["comments"]["nodes"].append(
        {
            "createdAt": "2026-11-24T23:20:00Z",
            "author": {"login": "dieterolson"},
            "body": "retry authorized for this head",
        }
    )
    _, released = _plan([node], pass_at=PASS_BEFORE_DEQUEUE)
    assert released == []


def test_unauthorized_comment_does_not_lift_a_manual_dequeue() -> None:
    """An unrelated commenter cannot authorize requeue through the production node."""
    node = _with_head(_open_pr_node(71, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["timelineItems"] = {"nodes": [_removal("2026-11-24T23:07:31Z", "MANUAL")]}
    node["comments"] = {
        "nodes": [
            {
                "createdAt": "2026-11-24T23:20:00Z",
                "author": {"login": "unrelated-commenter"},
                "body": "retry authorized for this head",
            }
        ]
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    assert candidate.comment_bodies[-1][1] == "unrelated-commenter"
    _, disarms = _plan([node], pass_at=PASS_BEFORE_DEQUEUE)
    assert [action.detail for action in disarms] == ["manual_dequeue"]


def test_barb_direction_lifts_a_manual_dequeue() -> None:
    node = _with_head(_open_pr_node(73, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["timelineItems"] = {"nodes": [_removal("2026-11-24T23:07:31Z", "MANUAL")]}
    node["comments"] = {
        "nodes": [
            {
                "createdAt": "2026-11-24T23:20:00Z",
                "author": {"login": "openbot-barb"},
                "body": "Barb direction: retry authorized for this head",
            }
        ]
    }
    _, released = _plan([node])
    assert released == []


def test_repeated_bare_timeouts_fail_closed_as_unknown() -> None:
    """#5271: a bare timeout names no cause, so no same-head retry is offered."""
    node = _with_head(_open_pr_node(76, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    checks = [_check("unit tests", "TIMED_OUT")]
    node["timelineItems"] = {
        "nodes": [
            _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", checks, run_id=21),
            _removal_with_checks("2026-11-24T22:40:00Z", "CI_FAILURE", checks, run_id=22),
        ]
    }
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["unknown_merge_group"]


def _manual_retry_node(number: int, login: str) -> dict:
    """Armed PR manually dequeued, then a later retry note from ``login``."""
    node = _with_head(_open_pr_node(number, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["timelineItems"] = {"nodes": [_removal("2026-11-24T23:07:31Z", "MANUAL")]}
    node["comments"] = {
        "nodes": [
            {
                "createdAt": "2026-11-24T23:20:00Z",
                "author": {"login": login},
                "body": "retry authorized for this head",
            }
        ]
    }
    return node


def test_deceptive_login_does_not_lift_a_manual_dequeue() -> None:
    """``not-barb`` contains the Barb token and still is not an authorized identity."""
    for number, login in ((81, "not-barb"), (82, "unrelated-barb")):
        node = _manual_retry_node(number, login)
        candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
        assert candidate.comment_bodies[-1][1] == login
        _, disarms = _plan([node], pass_at=PASS_BEFORE_DEQUEUE)
        assert [action.detail for action in disarms] == ["manual_dequeue"]


def test_openbotgit_login_no_longer_lifts_a_manual_dequeue() -> None:
    """FC-021 (#5147): openbotgit awaits allowlist disposition and fails closed."""
    _, disarms = _plan([_manual_retry_node(83, "openbotgit[bot]")], pass_at=PASS_BEFORE_DEQUEUE)
    assert [action.detail for action in disarms] == ["manual_dequeue"]


def test_truncated_timeline_fails_closed_when_the_manual_dequeue_is_off_the_page() -> None:
    """Query shape: pageInfo.hasPreviousPage and only removals newer than the missing dequeue."""
    node = _with_head(_open_pr_node(84, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["timelineItems"] = {
        "pageInfo": {"hasPreviousPage": True, "hasNextPage": False},
        "nodes": [_removal(f"2026-11-24T23:{minute:02d}:00Z", "CI_FAILURE") for minute in range(40, 60)],
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    assert candidate.queue_history_truncated is True
    assert "MANUAL" not in {reason for _, reason in candidate.queue_removals}
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["incomplete_queue_history"]

    node["autoMergeRequest"] = None
    fresh = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(fresh)
    assert decision.action == ShepherdAction.SKIP
    assert decision.reason == IneligibleReason.INCOMPLETE_QUEUE_HISTORY


def test_timeline_truncated_before_the_head_does_not_hide_this_head() -> None:
    node = _with_head(_open_pr_node(85, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["timelineItems"] = {
        "pageInfo": {"hasPreviousPage": True, "hasNextPage": False},
        "nodes": [_removal("2026-11-24T21:00:00Z", "CI_FAILURE")],
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    assert candidate.queue_history_truncated is False
    _, disarms = _plan([node])
    assert disarms == []


def _owner_note(at: str, body: str, login: str = "dieterolson") -> dict[str, object]:
    return {"createdAt": at, "author": {"login": login}, "body": body}


def test_owner_unarmed_note_alone_blocks_arm_until_authorized_release() -> None:
    """An owner unarmed instruction is enough. No manual removal or deterministic checks required."""
    node = _with_head(_open_pr_node(91, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["comments"] = {
        "nodes": [_owner_note("2026-11-24T23:10:36Z", "owner-directed unarmed note; do not requeue this head")]
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.SKIP
    assert decision.reason == IneligibleReason.OWNER_UNARMED
    assert decision.detail == "owner_unarmed"
    arms, _ = _plan([node])
    assert arms == []

    node["comments"]["nodes"].append(_owner_note("2026-11-24T23:40:00Z", "retry authorized for this head"))
    released = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    assert evaluate_pr_shepherd_eligibility(released).reason != IneligibleReason.OWNER_UNARMED
    armed, _ = _plan([node])
    assert [action.pr_number for action in armed] == [91]


def test_new_head_does_not_release_an_owner_unarmed_hold() -> None:
    """A later commit is not an authorized release. The note predates this head and still holds."""
    new_head = "c" * 40
    node = _with_head(_open_pr_node(92, paths=["docs/readme.md"]), new_head, "2026-11-25T01:00:00Z")
    node["comments"] = {
        "nodes": [_owner_note("2026-11-24T23:10:36Z", "owner-directed unarmed note; do not requeue this head")]
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=new_head)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.SKIP
    assert decision.detail == "owner_unarmed"
    assert [action.pr_number for action in _plan([node])[0]] == []


def test_truncated_comment_history_fails_closed_when_the_owner_note_is_off_the_page() -> None:
    node = _with_head(_open_pr_node(93, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["comments"] = {
        "pageInfo": {"hasPreviousPage": True, "hasNextPage": False},
        "nodes": [_owner_note("2026-11-24T23:50:00Z", "shipping the docs fix", login="teammate")],
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.SKIP
    assert decision.reason == IneligibleReason.INCOMPLETE_COMMENT_HISTORY
    assert decision.detail == "incomplete_comment_history"
    assert [action.pr_number for action in _plan([node])[0]] == []


def test_visible_retry_covers_comments_older_than_a_truncated_page() -> None:
    node = _with_head(_open_pr_node(94, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["comments"] = {
        "pageInfo": {"hasPreviousPage": True, "hasNextPage": False},
        "nodes": [_owner_note("2026-11-24T23:40:00Z", "retry authorized for this head")],
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail != "incomplete_comment_history"
    assert decision.reason != IneligibleReason.OWNER_UNARMED
    assert [action.pr_number for action in _plan([node])[0]] == [94]


def test_truncated_check_pages_fail_closed_when_deterministic_runs_may_be_off_page() -> None:
    """checkSuites(first: 5) / checkRuns(first: 20) must not look complete when another page exists."""
    node = _with_head(_open_pr_node(95, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    visible = [_check("queue entry", "FAILURE", summary="job failed without a classified cause")]
    first = _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", visible, run_id=41)
    second = _removal_with_checks("2026-11-24T22:40:00Z", "CI_FAILURE", visible, run_id=42)
    for event in (first, second):
        event["beforeCommit"]["checkSuites"]["pageInfo"] = {"hasNextPage": True}
        event["beforeCommit"]["checkSuites"]["nodes"][0]["checkRuns"]["pageInfo"] = {"hasNextPage": True}
    node["timelineItems"] = {"nodes": [first, second]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.SKIP
    assert decision.reason == IneligibleReason.INCOMPLETE_CHECK_PAGE
    assert decision.detail == "incomplete_check_page"
    assert [action.pr_number for action in _plan([node])[0]] == []


def test_a_later_check_suite_page_can_hide_a_deterministic_merge_group_suite() -> None:
    """A visible transient merge_group suite is not the whole connection.

    ``hasNextPage`` means a later suite can still be the deterministic failure.
    Requeue stays closed until that page is fetched.
    """
    node = _with_head(_open_pr_node(96, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    transient = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    first = _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", transient, run_id=51)
    other_app = {
        "conclusion": None,
        "workflowRun": None,
        "checkRuns": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    }
    suites = first["beforeCommit"]["checkSuites"]
    merge_group = suites["nodes"][0]
    merge_group["checkRuns"]["pageInfo"] = {"hasNextPage": False}
    suites["pageInfo"] = {"hasNextPage": True, "endCursor": "suite-2"}
    suites["nodes"] = [other_app, merge_group]
    node["timelineItems"] = {"nodes": [first]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.DISARM
    assert decision.detail == "incomplete_check_page"
    arms, disarms = _plan([node])
    assert arms == []
    assert [action.pr_number for action in disarms] == [96]


def test_a_fetched_later_suite_page_suppresses_the_hidden_deterministic_run() -> None:
    transient = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    first = _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", transient, run_id=51)
    second = _removal_with_checks("2026-11-24T22:40:00Z", "CI_FAILURE", transient, run_id=53)
    for event in (first, second):
        event["beforeCommit"]["checkSuites"]["pageInfo"] = {"hasNextPage": True, "endCursor": "suite-2"}
    hidden = {
        "conclusion": "FAILURE",
        "workflowRun": {"event": "merge_group", "databaseId": 52},
        "checkRuns": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [_check("stale generated typescript"), _check("hash-seed determinism")],
        },
    }
    page = {"pageInfo": {"hasNextPage": False}, "nodes": [hidden]}
    bare = _with_head(_open_pr_node(99, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    bare["timelineItems"] = {
        "nodes": [
            {"createdAt": event["createdAt"], "reason": "CI_FAILURE", "beforeCommit": {"oid": "m" * 40}}
            for event in (first, second)
        ]
    }
    enriched = enrich_open_pr_nodes(
        [bare],
        fetch_checks=lambda _number: [first, second],
        fetch_suite_page=lambda oid, cursor: page if oid == "m" * 40 and cursor == "suite-2" else {},
    )
    stitched = enriched[0]["timelineItems"]["nodes"][0]["beforeCommit"]["checkSuites"]
    assert append_check_suite_page(first["beforeCommit"]["checkSuites"], page)["pageInfo"]["hasNextPage"] is False
    assert any(suite.get("workflowRun", {}).get("databaseId") == 52 for suite in stitched["nodes"])
    candidate = node_to_candidate(REPO, enriched[0], is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail == "deterministic_merge_group"
    assert decision.reason == IneligibleReason.DETERMINISTIC_REQUEUE


def test_an_empty_suite_page_fetch_stays_fail_closed() -> None:
    """A page fetch with no pageInfo is unread, not a completed connection.

    CI mypy rejected ``dict(info)`` when pageInfo was not a mapping. Treating
    that missing page as complete would hide a deterministic run still off-page.
    """
    transient = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    first = _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", transient, run_id=51)
    second = _removal_with_checks("2026-11-24T22:40:00Z", "CI_FAILURE", transient, run_id=53)
    for event in (first, second):
        event["beforeCommit"]["checkSuites"]["pageInfo"] = {"hasNextPage": True, "endCursor": "suite-2"}
    bare = _with_head(_open_pr_node(100, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    bare["timelineItems"] = {
        "nodes": [
            {"createdAt": event["createdAt"], "reason": "CI_FAILURE", "beforeCommit": {"oid": "m" * 40}}
            for event in (first, second)
        ]
    }
    enriched = enrich_open_pr_nodes(
        [bare],
        fetch_checks=lambda _number: [first, second],
        fetch_suite_page=lambda _oid, _cursor: {},
    )
    stitched = enriched[0]["timelineItems"]["nodes"][0]["beforeCommit"]["checkSuites"]
    assert stitched["pageInfo"]["hasNextPage"] is True
    candidate = node_to_candidate(REPO, enriched[0], is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.SKIP
    assert decision.detail == "incomplete_check_page"
    assert decision.reason == IneligibleReason.INCOMPLETE_CHECK_PAGE


def test_truncated_suites_fail_closed_when_no_merge_group_suite_was_returned() -> None:
    """A later page can still hide the merge_group suite when this page has none."""
    node = _with_head(_open_pr_node(97, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    checks = [_check("unit tests")]
    event = _removal_with_checks(
        "2026-11-24T22:05:00Z",
        "CI_FAILURE",
        checks,
        event="pull_request",
        run_id=61,
    )
    event["beforeCommit"]["checkSuites"]["pageInfo"] = {"hasNextPage": True}
    node["timelineItems"] = {"nodes": [event]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.SKIP
    assert decision.reason == IneligibleReason.INCOMPLETE_CHECK_PAGE
    assert decision.detail == "incomplete_check_page"


def test_a_status_mention_of_unarmed_is_not_an_owner_hold() -> None:
    """The bare word unarmed in a status note is not an instruction to stay unarmed."""
    node = _with_head(_open_pr_node(98, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["comments"] = {"nodes": [_owner_note("2026-11-24T23:10:36Z", "the PR was unarmed because the queue bounced")]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail != "owner_unarmed"
    assert decision.reason != IneligibleReason.OWNER_UNARMED
    assert [action.pr_number for action in _plan([node])[0]] == [98]


def test_unclassified_failures_fail_closed_as_unknown() -> None:
    """#5271: a failure whose text never names a defect is not retried as a flake."""
    node = _with_head(_open_pr_node(77, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    checks = [_check("queue entry", "FAILURE", summary="job failed without a classified cause")]
    node["timelineItems"] = {
        "nodes": [
            _removal_with_checks("2026-11-24T22:05:00Z", "CI_FAILURE", checks, run_id=31),
            _removal_with_checks("2026-11-24T22:40:00Z", "CI_FAILURE", checks, run_id=32),
        ]
    }
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    assert ("unknown", "queue entry") in {
        (kind, signature) for _, kind, signature, *_ in candidate.merge_group_failures
    }
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail == "unknown_merge_group"
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["unknown_merge_group"]


# ---------------------------------------------------------------- UD#16080 check-run pages (#4817)

UD16080 = 16080
#: Live CheckSuite global-id shape captured from UpstreamDrift on 2026-11-30.
SUITE_ID = "CS_kwDOQqJAi88AAAAdJXdiYg"


def _green_runs(count: int, prefix: str = "queue check") -> list[dict[str, str]]:
    return [_check(f"{prefix} {index}", "SUCCESS") for index in range(count)]


def _16080_removal(at: str) -> dict[str, object]:
    """One UD#16080 bounce: a merge-group suite whose visible run page is truncated.

    Every visible run passed; ``hasNextPage`` alone is what the shepherd read as
    "checks may hide a failure" and ejected on.
    """
    return {
        "createdAt": at,
        "reason": "CI_FAILURE",
        "beforeCommit": {
            "oid": "m" * 40,
            "checkSuites": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [
                    {
                        "id": SUITE_ID,
                        "conclusion": None,
                        "workflowRun": {"event": "merge_group", "databaseId": 7},
                        "checkRuns": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "runs-2"},
                            "nodes": _green_runs(20),
                        },
                    }
                ],
            },
        },
    }


def _16080_events(at: str = "2026-11-30T15:10:00Z") -> list[dict[str, object]]:
    return [_16080_removal(at)]


def _bare_16080_node() -> dict:
    node = _with_head(_open_pr_node(UD16080, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["timelineItems"] = {
        "nodes": [
            {"createdAt": event["createdAt"], "reason": "CI_FAILURE", "beforeCommit": {"oid": "m" * 40}}
            for event in _16080_events()
        ]
    }
    return node


def _enrich_16080(fetch_run_page) -> dict:
    enriched = enrich_open_pr_nodes(
        [_bare_16080_node()],
        fetch_checks=lambda _number: _16080_events(),
        fetch_suite_page=lambda _oid, _cursor: {},
        fetch_run_page=fetch_run_page,
    )
    return enriched[0]


def test_ud16080_paginated_run_pages_admit_without_a_false_ejection() -> None:
    """Reading the whole run connection admits the PR instead of ejecting it (#4817).

    Page two is green, so the bounce stays unclassified and the PR stays armable.
    """
    fetched: list[tuple[str, str]] = []
    page_two = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": _green_runs(60)}

    def fetch_run_page(suite_id: str, cursor: str) -> dict:
        fetched.append((suite_id, cursor))
        return page_two

    enriched = _enrich_16080(fetch_run_page)
    assert fetched == [(SUITE_ID, "runs-2")]
    assert evidence_from_node(enriched)["checks_truncated"] is False
    candidate = node_to_candidate(REPO, enriched, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail != "incomplete_check_page"
    assert decision.reason != IneligibleReason.INCOMPLETE_CHECK_PAGE
    arms, disarms = _plan([enriched])
    assert [action.pr_number for action in arms] == [UD16080]
    assert disarms == []


def test_ud16080_unreadable_run_page_fetch_stays_fail_closed() -> None:
    """An empty run page is unread, not a completed connection (#4817 item 1)."""
    enriched = _enrich_16080(lambda _suite_id, _cursor: {})
    assert evidence_from_node(enriched)["checks_truncated"] is True
    candidate = node_to_candidate(REPO, enriched, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.reason == IneligibleReason.INCOMPLETE_CHECK_PAGE
    assert decision.detail == "incomplete_check_page"


def test_ud16080_run_walk_stops_at_the_hard_page_cap_and_fails_closed() -> None:
    """A connection that never ends is bounded, then stays incomplete_check_page."""
    calls: list[tuple[str, str]] = []

    def endless(suite_id: str, cursor: str) -> dict:
        calls.append((suite_id, cursor))
        return {"pageInfo": {"hasNextPage": True, "endCursor": f"{cursor}-next"}, "nodes": _green_runs(20)}

    enriched = _enrich_16080(endless)
    assert len(calls) == MAX_CHECK_RUN_PAGES, "the walk must stop exactly at the cap"
    assert evidence_from_node(enriched)["checks_truncated"] is True
    candidate = node_to_candidate(REPO, enriched, is_drained=False, head_sha=HEAD)
    assert evaluate_pr_shepherd_eligibility(candidate).detail == "incomplete_check_page"


def test_ud16080_suite_without_a_global_id_stays_fail_closed() -> None:
    """No id means no way to page; truncation keeps its fail-closed meaning."""
    no_id = _16080_events()[0]
    del no_id["beforeCommit"]["checkSuites"]["nodes"][0]["id"]
    bare = _bare_16080_node()
    without_id = enrich_open_pr_nodes(
        [bare],
        fetch_checks=lambda _number: [no_id],
        fetch_suite_page=lambda _oid, _cursor: {},
        fetch_run_page=lambda _suite_id, _cursor: {"pageInfo": {"hasNextPage": False}, "nodes": []},
    )
    assert evidence_from_node(without_id[0])["checks_truncated"] is True


def test_pull_request_suite_run_pages_are_not_fetched() -> None:
    """Only merge-group suites feed classification; their pages cost no requests."""
    event = _16080_removal("2026-11-30T15:10:00Z")
    event["beforeCommit"]["checkSuites"]["nodes"][0]["workflowRun"] = {"event": "pull_request", "databaseId": 8}
    calls: list[tuple[str, str]] = []
    enriched = enrich_open_pr_nodes(
        [_bare_16080_node()],
        fetch_checks=lambda _number: [event],
        fetch_suite_page=lambda _oid, _cursor: {},
        fetch_run_page=lambda suite_id, cursor: (calls.append((suite_id, cursor)), {})[1],
    )
    assert calls == []
    assert evidence_from_node(enriched[0])["checks_truncated"] is False


def test_deterministic_run_on_a_later_run_page_still_suppresses_requeue() -> None:
    """Completing the page is what lets a hidden real failure be seen, not ignored."""
    failing = {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [_check("stale generated typescript"), _check("hash-seed determinism")],
    }
    first = _16080_removal("2026-11-30T15:10:00Z")
    second = _16080_removal("2026-11-30T15:40:00Z")
    bare = _with_head(_open_pr_node(16098, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    bare["timelineItems"] = {
        "nodes": [
            {"createdAt": event["createdAt"], "reason": "CI_FAILURE", "beforeCommit": {"oid": "m" * 40}}
            for event in (first, second)
        ]
    }
    enriched = enrich_open_pr_nodes(
        [bare],
        fetch_checks=lambda _number: [first, second],
        fetch_suite_page=lambda _oid, _cursor: {},
        fetch_run_page=lambda _suite_id, _cursor: failing,
    )
    candidate = node_to_candidate(REPO, enriched[0], is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail == "deterministic_merge_group"
    assert decision.reason == IneligibleReason.DETERMINISTIC_REQUEUE


def test_append_check_run_page_clears_the_backward_cursor_of_the_stitched_page() -> None:
    """The stitched connection holds every run since the head, so nothing precedes it."""
    connection = {"pageInfo": {"hasNextPage": True, "endCursor": "runs-2"}, "nodes": _green_runs(20)}
    page = {"pageInfo": {"hasNextPage": False, "hasPreviousPage": True, "endCursor": None}, "nodes": _green_runs(5)}
    stitched = append_check_run_page(connection, page)
    assert len(stitched["nodes"]) == 25
    assert stitched["pageInfo"]["hasNextPage"] is False
    assert not stitched["pageInfo"].get("hasPreviousPage")
    unread = append_check_run_page(stitched, {})
    assert unread == stitched


def test_removal_queries_expose_the_run_cursor_and_the_suite_id() -> None:
    """Without endCursor (or an id) on page one, no follower could ever page the runs."""
    for query in (REMOVAL_CHECKS_QUERY, CHECK_SUITES_PAGE_QUERY):
        assert re.search(
            r"checkRuns\(first: 20\)\s*\{\s*totalCount\s+pageInfo\s*\{\s*hasNextPage\s+endCursor\s*\}", query
        ), query
        assert re.search(r"nodes\s*\{\s*id\b", query), query


def test_check_runs_page_query_shape_and_node_budget() -> None:
    assert "node(id: $id)" in CHECK_RUNS_PAGE_QUERY
    assert "checkRuns(first: 20, after: $after)" in CHECK_RUNS_PAGE_QUERY
    assert "hasNextPage endCursor" in CHECK_RUNS_PAGE_QUERY
    for field in ("name", "conclusion", "title", "summary", "totalCount"):
        assert re.search(rf"\b{field}\b", CHECK_RUNS_PAGE_QUERY), field
    assert graphql_connection_node_count(CHECK_RUNS_PAGE_QUERY) <= GRAPHQL_NODE_LIMIT


class _ShepherdGhStub:
    """Canned gh answers keyed by which shepherd query the script actually issued."""

    def __init__(self, *, snapshot_node: dict[str, Any], removal_events: list[dict[str, Any]], run_page: dict) -> None:
        self._snapshot_node = snapshot_node
        self._removal_events = removal_events
        self._run_page = run_page
        self.seen: list[str] = []
        self.slept: list[float] = []
        self.run_pages: dict[str, dict[str, Any]] = {}
        self.run_cursors: list[str] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        query = next(part[len("query=") :] for part in cmd if part.startswith("query="))
        if "node(id: $id)" in query:
            self.seen.append("run_page")
            cursor = next(part.removeprefix("after=") for part in cmd if part.startswith("after="))
            self.run_cursors.append(cursor)
            page = self.run_pages[cursor] if self.run_pages else self._run_page
            data: dict[str, Any] = {"data": {"node": {"checkRuns": page}}}
        elif "pullRequest(number: $number)" in query:
            self.seen.append("removals")
            data = {"data": {"repository": {"pullRequest": {"timelineItems": {"nodes": self._removal_events}}}}}
        else:
            self.seen.append("snapshot")
            data = {
                "data": {
                    "repository": {
                        "mergeQueue": {"entries": {"totalCount": 0}},
                        "armedPullRequests": {"totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False}},
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [self._snapshot_node],
                        },
                    }
                }
            }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")

    def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def test_script_graphql_walks_check_run_pages_offline() -> None:
    """scripts/merge_shepherd_pass.py wires the run-page seam end to end (#4817)."""
    stub = _ShepherdGhStub(
        snapshot_node=_bare_16080_node(),
        removal_events=_16080_events(),
        run_page={"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": _green_runs(60)},
    )
    payload = msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)
    nodes, _, _ = graphql_nodes(payload)
    assert stub.seen == ["snapshot", "removals", "run_page"]
    assert stub.slept == []
    assert evidence_from_node(nodes[0])["checks_truncated"] is False


def _paged_run_replay(
    pr: int,
    count: int,
    *,
    manual_removal: bool = False,
    commitless_reason: str | None = None,
) -> _ShepherdGhStub:
    runs = _green_runs(count)
    runs[-1] = _check("quality-gate", "SUCCESS")
    pages = [
        {
            "totalCount": count,
            "nodes": runs[start : start + 20],
            "pageInfo": {"hasNextPage": start + 20 < count, "endCursor": f"after-{start + 20}"},
        }
        for start in range(0, count, 20)
    ]
    snapshot = _bare_16080_node()
    snapshot["number"] = pr
    events: list[dict[str, Any]] = _16080_events()
    events[0]["beforeCommit"]["checkSuites"]["nodes"][0]["checkRuns"] = pages[0]
    if manual_removal:
        removal = {"createdAt": "2026-11-30T16:00:00Z", "reason": "manual", "beforeCommit": None}
        snapshot["timelineItems"]["nodes"].append(removal.copy())
        events.append(removal)
    if commitless_reason:
        removal = {"createdAt": "2026-11-30T16:05:00Z", "reason": commitless_reason, "beforeCommit": None}
        snapshot["timelineItems"]["nodes"].append(removal.copy())
        events.append(removal)
    stub = _ShepherdGhStub(snapshot_node=snapshot, removal_events=events, run_page={})
    stub.run_pages = {f"after-{i * 20}": page for i, page in enumerate(pages[1:], start=1)}
    return stub


@pytest.mark.parametrize(("pr", "count"), [(15582, 94), (15632, 56)])
def test_large_check_run_history_with_commitless_manual_dequeue(pr: int, count: int) -> None:
    stub = _paged_run_replay(pr, count, manual_removal=True)
    nodes, _, _ = graphql_nodes(msp._graphql("D-sorganization", "UpstreamDrift", runner=stub))
    assert stub.run_cursors == [f"after-{i}" for i in range(20, count, 20)]
    removal = nodes[0]["timelineItems"]["nodes"][0]
    runs = removal["beforeCommit"]["checkSuites"]["nodes"][0]["checkRuns"]["nodes"]
    assert runs == [*_green_runs(count)[:-1], _check("quality-gate", "SUCCESS")]
    assert evidence_from_node(nodes[0])["checks_truncated"] is False
    assert [action.pr_number for action in _plan(nodes)[0]] == [pr]


@pytest.mark.parametrize(("pr", "count"), [(16178, 50), (16169, 58)])
def test_commitless_merge_conflict_keeps_a_full_check_page(pr: int, count: int) -> None:
    """A null merge commit is not an unread check page at the 50-run boundary.

    After #4863, UpstreamDrift #16178 (50 check runs) and #16169 (58) were still
    dequeued ``incomplete_check_page``. Their removal timeline is an explicit
    null ``beforeCommit`` on ``merge_conflict``, while the merge-group run
    connection of that same size is fully readable. Both reads of that null
    must stay null, and the paged runs must still be collected.
    """
    stub = _paged_run_replay(pr, count, commitless_reason="merge_conflict")
    stub._snapshot_node["mergeQueueEntry"] = {"position": 1, "state": "AWAITING_CHECKS"}
    nodes, _, _ = graphql_nodes(msp._graphql("D-sorganization", "UpstreamDrift", runner=stub))
    assert stub.run_cursors == [f"after-{i}" for i in range(20, count, 20)]
    conflict = nodes[0]["timelineItems"]["nodes"][-1]
    assert conflict["beforeCommit"] is None
    runs = nodes[0]["timelineItems"]["nodes"][0]["beforeCommit"]["checkSuites"]["nodes"][0]["checkRuns"]["nodes"]
    assert len(runs) == count
    assert evidence_from_node(nodes[0])["checks_truncated"] is False
    candidate = node_to_candidate(REPO, nodes[0], is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail != "incomplete_check_page"
    assert decision.reason != IneligibleReason.INCOMPLETE_CHECK_PAGE


def test_null_detail_does_not_hide_a_named_removal_commit() -> None:
    """A detail null leaves a snapshot commit unread, so the page stays fail-closed."""
    stub = _paged_run_replay(16178, 50)
    stub._removal_events[0]["beforeCommit"] = None
    nodes, _, _ = graphql_nodes(msp._graphql("D-sorganization", "UpstreamDrift", runner=stub))
    removal = nodes[0]["timelineItems"]["nodes"][0]
    assert removal["beforeCommit"] == {"oid": "m" * 40}
    assert evidence_from_node(nodes[0])["checks_truncated"] is True
    candidate = node_to_candidate(REPO, nodes[0], is_drained=False, head_sha=HEAD)
    assert evaluate_pr_shepherd_eligibility(candidate).detail == "incomplete_check_page"


@pytest.mark.parametrize("invalid_page", ["short", "missing_flag", "cursor_cycle", "api_failure", "invalid_json"])
def test_incomplete_check_run_walk_stays_fail_closed(invalid_page: str) -> None:
    stub = _paged_run_replay(15582, 94)
    if invalid_page == "cursor_cycle":
        stub.run_pages["after-40"]["pageInfo"]["endCursor"] = "after-20"
    else:
        last_page = stub.run_pages["after-80"]
        if invalid_page == "short":
            last_page["nodes"].pop()
        elif invalid_page == "missing_flag":
            del last_page["pageInfo"]["hasNextPage"]

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if "after=after-80" in cmd:
            if invalid_page == "api_failure":
                return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")
            if invalid_page == "invalid_json":
                return subprocess.CompletedProcess(cmd, 0, '{"data":', "")
        return stub(cmd)

    nodes, _, _ = graphql_nodes(msp._graphql("D-sorganization", "UpstreamDrift", runner=runner, sleep=stub._sleep))
    if invalid_page == "cursor_cycle":
        assert stub.run_cursors == ["after-20", "after-40"]
    candidate = node_to_candidate(REPO, nodes[0], is_drained=False, head_sha=HEAD)
    assert evaluate_pr_shepherd_eligibility(candidate).reason == IneligibleReason.INCOMPLETE_CHECK_PAGE
    assert _plan(nodes)[0] == []


def _owner_approval(at: str, login: str = "dieterolson") -> dict[str, object]:
    return {
        "state": "APPROVED",
        "submittedAt": at,
        "author": {"login": login},
        "body": "approved",
        "commit": {"oid": HEAD},
    }


def _ready_for_review(at: str) -> dict[str, object]:
    return {"nodes": [{"createdAt": at}]}


def _label_nodes(*names: str) -> dict[str, object]:
    return {"nodes": [{"name": name} for name in names]}


def _unarmed_comment_node(number: int) -> dict:
    node = _with_head(_open_pr_node(number, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["comments"] = {
        "nodes": [_owner_note("2026-11-24T23:10:36Z", "owner-directed unarmed note; do not requeue this head")]
    }
    return node


def _historical_manual_node(number: int) -> dict:
    node = _with_head(_open_pr_node(number, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["timelineItems"] = {"nodes": [_removal("2026-11-24T23:07:31Z", "MANUAL")]}
    return node


def test_open_pr_query_reads_the_description_and_ready_for_review() -> None:
    """Production snapshot must carry the stamps this release compares."""
    assert "lastEditedAt" in OPEN_PRS_QUERY
    assert "readyForReviewEvents:" in OPEN_PRS_QUERY
    assert "READY_FOR_REVIEW_EVENT" in OPEN_PRS_QUERY


def test_newer_owner_approval_releases_a_stale_owner_unarmed_comment() -> None:
    node = _unarmed_comment_node(4906)
    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:40:00Z")]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail != "owner_unarmed"
    assert decision.reason != IneligibleReason.OWNER_UNARMED
    assert [action.pr_number for action in _plan([node])[0]] == [4906]


def test_owner_unblock_comment_releases_a_stale_owner_unarmed_note() -> None:
    node = _unarmed_comment_node(4907)
    node["comments"]["nodes"].append(_owner_note("2026-11-24T23:40:00Z", "Owner unblock approved"))
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.reason != IneligibleReason.OWNER_UNARMED
    assert [action.pr_number for action in _plan([node])[0]] == [4907]


def test_ready_for_review_releases_a_stale_owner_unarmed_note() -> None:
    node = _unarmed_comment_node(4908)
    node["readyForReviewEvents"] = _ready_for_review("2026-11-24T23:50:00Z")
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.reason != IneligibleReason.OWNER_UNARMED
    assert [action.pr_number for action in _plan([node])[0]] == [4908]


def test_owner_unarmed_newer_than_the_owner_approval_still_blocks() -> None:
    node = _unarmed_comment_node(4909)
    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:00:00Z")]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.action == ShepherdAction.SKIP
    assert decision.detail == "owner_unarmed"
    assert _plan([node])[0] == []


def test_pr_description_owner_unarmed_blocks_until_a_newer_owner_approval() -> None:
    """The description is a hold even when a non-owner wrote it."""
    node = _with_head(_open_pr_node(4910, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["author"] = {"login": "d-sorgcursoragent"}
    node["body"] = "Ship the docs fix. Do not requeue until the owner says otherwise."
    node["createdAt"] = "2026-11-24T23:10:36Z"
    held = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(held)
    assert decision.reason == IneligibleReason.OWNER_UNARMED
    assert decision.detail == "owner_unarmed"
    assert _plan([node])[0] == []

    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:40:00Z")]}
    released = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    assert evaluate_pr_shepherd_eligibility(released).reason != IneligibleReason.OWNER_UNARMED
    assert [action.pr_number for action in _plan([node])[0]] == [4910]


def test_historical_manual_dequeue_releases_when_the_owner_approval_is_newer() -> None:
    node = _historical_manual_node(4911)
    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:40:00Z")]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail != "manual_dequeue"
    assert decision.reason not in {IneligibleReason.MANUAL_DEQUEUE, IneligibleReason.RETRY_SUPPRESSED}
    _, disarms = _plan([node], pass_at=PASS_BEFORE_DEQUEUE)
    assert disarms == []


def test_owner_unblock_releases_a_historical_manual_dequeue() -> None:
    node = _historical_manual_node(4912)
    node["comments"] = {"nodes": [_owner_note("2026-11-24T23:40:00Z", "Owner unblock approved")]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.reason != IneligibleReason.MANUAL_DEQUEUE
    assert decision.reason != IneligibleReason.RETRY_SUPPRESSED
    _, disarms = _plan([node], pass_at=PASS_BEFORE_DEQUEUE)
    assert disarms == []


def test_ready_for_review_releases_a_historical_manual_dequeue() -> None:
    node = _historical_manual_node(4913)
    node["readyForReviewEvents"] = _ready_for_review("2026-11-24T23:50:00Z")
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.reason not in {IneligibleReason.MANUAL_DEQUEUE, IneligibleReason.RETRY_SUPPRESSED}
    _, disarms = _plan([node], pass_at=PASS_BEFORE_DEQUEUE)
    assert disarms == []


def test_manual_dequeue_newer_than_the_owner_approval_still_blocks() -> None:
    node = _historical_manual_node(4914)
    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:00:00Z")]}
    _, disarms = _plan([node], pass_at=PASS_BEFORE_DEQUEUE)
    assert [action.detail for action in disarms] == ["manual_dequeue"]


def test_needs_canonical_model_keeps_a_stale_manual_dequeue() -> None:
    """A fresh independent pass would otherwise supersede the dequeue (#4831)."""
    node = _historical_manual_node(4915)
    node["labels"] = _label_nodes("needs-canonical-model")
    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:40:00Z")]}
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["manual_dequeue"]


def test_do_not_merge_keeps_a_stale_owner_unarmed_description() -> None:
    node = _with_head(_open_pr_node(4916, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["autoMergeRequest"] = {"enabledAt": HEAD_AT}
    node["author"] = {"login": "d-sorgcursoragent"}
    node["body"] = "Do not requeue this head."
    node["createdAt"] = "2026-11-24T23:10:36Z"
    node["labels"] = _label_nodes("do-not-merge")
    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:40:00Z")]}
    _, disarms = _plan([node])
    assert [action.detail for action in disarms] == ["owner_unarmed"]


def test_needs_canonical_model_alone_does_not_invent_an_unarmed_hold() -> None:
    node = _with_head(_open_pr_node(4917, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["labels"] = _label_nodes("needs-canonical-model")
    arms, disarms = _plan([node])
    assert disarms == []
    assert [action.pr_number for action in arms] == [4917]


def test_another_login_cannot_release_owner_unarmed_with_an_approval_or_unblock() -> None:
    node = _unarmed_comment_node(4918)
    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:40:00Z", login="not-dieterolson")]}
    node["comments"]["nodes"].append(
        _owner_note("2026-11-24T23:45:00Z", "Owner unblock approved", login="not-dieterolson")
    )
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail == "owner_unarmed"
    assert _plan([node])[0] == []


def test_owner_approval_does_not_release_a_deterministic_merge_group() -> None:
    node = _with_head(_open_pr_node(4919, paths=["docs/readme.md"]), HEAD, HEAD_AT)
    node["mergeGroupRuns"] = [_run(RUN_IDS[0]), _run(RUN_IDS[1])]
    node["reviews"] = {"nodes": [_owner_approval("2026-11-24T23:40:00Z")]}
    node["comments"] = {"nodes": [_owner_note("2026-11-24T23:10:36Z", "do not requeue this head")]}
    candidate = node_to_candidate(REPO, node, is_drained=False, head_sha=HEAD)
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail == "deterministic_merge_group"
    assert decision.reason == IneligibleReason.DETERMINISTIC_REQUEUE
    assert _plan([node])[0] == []
