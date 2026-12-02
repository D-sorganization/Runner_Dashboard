"""Comment history must be completed before the existing hold gate runs."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from coordination.merge_shepherd_comments import complete_comments
from coordination.merge_shepherd_requeue import evidence_from_node, suppression_detail


def page(ids, previous=False, cursor="older"):
    return {
        "totalCount": 12,
        "nodes": [
            {
                "id": str(i),
                "createdAt": f"2026-12-01T00:{i:02d}:00Z",
                "author": {"login": "dieterolson"},
                "body": "ordinary note",
            }
            for i in ids
        ],
        "pageInfo": {"hasPreviousPage": previous, "hasNextPage": False, "startCursor": cursor},
    }


def test_older_pages_are_prepended_without_losing_newest_evidence():
    calls = []

    def fetch(number, cursor):
        calls.append((number, cursor))
        return {**page(range(2)), "pageInfo": {"hasPreviousPage": False, "hasNextPage": True}}

    result = complete_comments({"number": 4807, "comments": page(range(2, 12), True)}, fetch)
    assert calls == [(4807, "older")]
    assert [n["id"] for n in result["comments"]["nodes"]] == [str(i) for i in range(12)]
    assert not result["comments"]["pageInfo"]["hasPreviousPage"]
    assert not result["comments"]["pageInfo"]["hasNextPage"]


@pytest.mark.parametrize(
    "broken",
    [
        {},
        page([], True),
        page(range(2, 12)),
        {**page(range(2)), "totalCount": 13},
        {**page(range(2)), "pageInfo": {"hasPreviousPage": False}},
    ],
)
def test_bad_pages_keep_history_incomplete(broken):
    node = {"number": 4807, "comments": page(range(2, 12), True)}
    assert complete_comments(node, lambda *_: broken) == node


def test_repeated_cursor_and_page_cap_fail_closed():
    node = {"number": 4807, "comments": page(range(2, 12), True)}
    calls = []

    def fetch(*args):
        calls.append(args)
        return page(range(2), True)

    assert complete_comments(node, fetch) == node
    assert len(calls) == 1


@pytest.mark.parametrize("hold", [False, True])
def test_completed_history_preserves_older_operator_hold(hold):
    older = page(range(2))
    if hold:
        older["nodes"][0]["body"] = "leave unarmed"
    node = complete_comments({"number": 4807, "comments": page(range(2, 12), True)}, lambda *_: older)
    evidence = evidence_from_node(node)
    detail = suppression_detail(
        head_sha="a" * 40,
        head_committed_at="",
        removals=(),
        failures=(),
        comments=evidence["comment_bodies"],
        comments_truncated=evidence["comments_truncated"],
    )
    assert detail == ("owner_unarmed" if hold else "")


def test_fetch_error_keeps_history_incomplete():
    node = {"number": 4807, "comments": page(range(2, 12), True)}

    def fetch(*_):
        raise OSError("gateway unavailable")

    assert complete_comments(node, fetch) == node


def test_page_budget_is_bounded(monkeypatch):
    import coordination.merge_shepherd_comments as comments

    monkeypatch.setattr(comments, "MAX_COMMENT_PAGES", 2)
    node = {"number": 4807, "comments": page(range(2, 12), True)}
    calls = []

    def fetch(*args):
        calls.append(args)
        return page([100 + len(calls)], True, cursor=str(len(calls)))

    assert complete_comments(node, fetch) == node
    assert len(calls) == 2


@pytest.mark.parametrize("cursor", [None, ""])
def test_missing_cursor_stays_incomplete(cursor):
    block = page(range(2, 12), True, cursor=cursor)
    node = {"number": 4807, "comments": block}
    assert complete_comments(node, lambda *_: pytest.fail("must not fetch")) == node


def test_off_page_current_head_rejection_is_still_a_veto():
    from datetime import UTC, datetime

    from coordination.merge_shepherd_exact_head import collect_review_passes_from_comments, pass_at_head

    head = "a" * 40
    older = page(range(2))
    older["nodes"][0].update(
        body=f"### Independent Exact-Head Acceptance Review (`claude` / `test`) — Verdict: `FIX-NEEDED @{head}`",
        author={"login": "d-sorgclaudeagent[bot]"},
    )
    node = complete_comments({"number": 4807, "comments": page(range(2, 12), True)}, lambda *_: older)
    passes = collect_review_passes_from_comments(node["comments"]["nodes"], 4807, author_login="d-sorgcodexagent[bot]")
    assert pass_at_head(passes, pr=4807, head_sha=head, now=datetime(2026, 12, 1, tzinfo=UTC)) == (
        False,
        "rejected_at_head",
    )


def test_multiple_distinct_older_pages_are_walked_to_completion():
    node = {"number": 16080, "comments": page(range(4, 12), True)}
    pages = iter([page(range(2, 4), True, cursor="oldest"), page(range(2))])
    result = complete_comments(node, lambda *_: next(pages))
    assert len(result["comments"]["nodes"]) == 12
    assert not result["comments"]["pageInfo"]["hasPreviousPage"]
