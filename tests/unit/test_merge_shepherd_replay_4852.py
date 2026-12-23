"""Panel th_72c8d05beb3c / Bob 18:00 PST: bounded queue and review replays."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

import pytest
from coordination.merge_shepherd import count_queue_bounces
from coordination.merge_shepherd_pass import OPEN_PRS_QUERY, plan_repo_pass

from tests.unit.test_exact_head_parser_alignment_4884 import explicit_pass_body
from tests.unit.test_merge_shepherd_hygiene_dequeue_4831 import (
    AD,
    RD,
    UD,
    UD_HEAD,
    UD_HEAD_AT,
    UD_PASS,
    _approval,
    _comment,
    _hygiene_body,
    _node,
    _removal,
)

HEAD = "4f60b028"
OLD = "3b3ccd56"


def _plan(repo: str, node: dict[str, Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    arms, skips, backoff = plan_repo_pass(
        repo,
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=[],
        now=datetime(2026, 12, 2, tzinfo=UTC),
    )
    assert backoff is False
    return arms, skips


def test_review_query_includes_completeness_evidence() -> None:
    selection = OPEN_PRS_QUERY.split("reviews(last: 10)", 1)[1].split("nodes", 1)[0]
    assert "totalCount" in selection
    assert "hasPreviousPage" in selection and "hasNextPage" in selection


def _review_node() -> dict[str, Any]:
    old = _approval("2026-11-29T05:46:48Z", OLD)
    old.update(id=6101620493, state="CHANGES_REQUESTED")
    current = _approval("2026-12-01T21:56:49Z", HEAD)
    current.update(id=6140870187, body=explicit_pass_body(HEAD))
    node = _node(
        16028,
        repo_head=HEAD,
        head_at="2026-12-01T20:00:00Z",
        removals=[],
        comments=[],
        reviews=[old, current],
    )
    node["reviewDecision"] = "CHANGES_REQUESTED"
    node["reviews"].update(totalCount=2, pageInfo={"hasPreviousPage": False, "hasNextPage": False})
    return node


def test_ud16028_superseded_review_does_not_mask_current_head_pass() -> None:
    arms, skips = _plan(UD, _review_node())
    assert [arm.pr_number for arm in arms] == [16028], skips


@pytest.mark.parametrize("missing", ["head", "reviews", "commit", "page", "count", "approval"])
def test_unproven_supersession_stays_blocked(missing: str) -> None:
    node = _review_node()
    if missing == "head":
        node["headRefOid"] = ""
    elif missing == "reviews":
        node.pop("reviews")
    elif missing == "commit":
        node["reviews"]["nodes"][0]["commit"] = {}
    elif missing == "page":
        node["reviews"]["pageInfo"]["hasPreviousPage"] = True
    elif missing == "count":
        node["reviews"]["totalCount"] = 3
    else:
        node["reviews"]["nodes"][1]["state"] = "DISMISSED"
    assert _plan(UD, node)[0] == []


@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "COMMENTED"])
def test_rd4807_same_head_objection_binds_even_before_a_later_pass(state: str) -> None:
    node = _review_node()
    node["number"] = 4807
    objection = node["reviews"]["nodes"][0]
    objection.update(state=state, commit={"oid": HEAD}, body=f"Blocking: FIX-NEEDED @{HEAD}")
    assert _plan(RD, node)[0] == []


def test_ad5924_hold_survives_supersession() -> None:
    node = _review_node()
    node["number"] = 5924
    node["labels"] = {"nodes": [{"name": "do-not-merge"}]}
    arms, skips = _plan(AD, node)
    assert arms == []
    assert skips[0]["reason"] == "label_do_not_merge"


def test_ud16080_guard_removals_outside_comment_window_do_not_spend_bounce_cap() -> None:
    node = _node(
        16080,
        repo_head=UD_HEAD,
        head_at=UD_HEAD_AT,
        removals=[_removal("2026-11-30T11:29:57Z"), _removal("2026-11-30T13:10:53Z")],
        comments=[],
        reviews=[_approval(UD_PASS, UD_HEAD)],
    )
    # A later PASS resolves the manual-dequeue gate; older guard audit comments
    # have fallen outside comments(last: 10). Neither manual removal is a build failure.
    assert count_queue_bounces(node) == 0
    assert [arm.pr_number for arm in _plan(UD, node)[0]] == [16080]
    failed = copy.deepcopy(node)
    failed["timelineItems"]["nodes"].extend(
        [
            _removal("2026-11-30T10:16:41Z", "failed_checks"),
            _removal("2026-12-01T14:30:24Z", "failed_checks"),
        ]
    )
    assert count_queue_bounces(failed) == 2
    arms, skips = _plan(UD, failed)
    assert arms == []
    # #5271: the two unproven failed_checks ejections are unknown evidence, which
    # the planner names before the bounce cap.
    assert skips[0]["reason"] == "retry_suppressed"


def test_real_failed_check_is_not_laundered_by_a_nearby_guard_note() -> None:
    node = _node(
        16080,
        repo_head=UD_HEAD,
        head_at=UD_HEAD_AT,
        removals=[_removal("2026-12-01T14:30:24Z", "failed_checks")],
        comments=[_comment("2026-12-01T14:30:26Z", _hygiene_body())],
        reviews=[_approval(UD_PASS, UD_HEAD)],
    )
    assert count_queue_bounces(node) == 1


@pytest.mark.parametrize("gate", ["checks", "missing_pass", "self_review"])
def test_supersession_preserves_other_gates(gate: str) -> None:
    node = _review_node()
    if gate == "checks":
        node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
    elif gate == "missing_pass":
        node["reviews"]["nodes"][1]["commit"]["oid"] = OLD
    else:
        node["reviews"]["nodes"][1]["author"] = node["author"]
    assert _plan(UD, node)[0] == []
