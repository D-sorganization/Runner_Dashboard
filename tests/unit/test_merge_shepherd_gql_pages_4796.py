"""#4796: the merge shepherd snapshot must fit GitHub's live GraphQL resource budget.

Live evidence (Runner_Dashboard, 2026-11-29/30): scheduled Merge shepherd runs
46353462775 and 46355106986 went red on ``D-sorganization/UpstreamDrift: gh: Resource
limits for this query exceeded.`` Replaying ``OPEN_PRS_QUERY`` against UpstreamDrift on
this laptop reproduced it: GitHub materialised the 100-PR snapshot only ~47 PR nodes deep
before rejecting every remaining node (errors on ``pullRequests.nodes[N].comments.nodes``,
``.reviews.nodes``, ``.timelineItems.nodes``), and the same document with ``first: 25``
returned a complete page. RD#4774 had already settled on 25 for the review-arm intake
snapshot for the same reason.

These tests pin the properties that make the pass work again:

* the outer open-PR connection is paged, so a repo's snapshot is never one oversized
  request and no longer silently stops at 100 PRs;
* every page still carries the *same* per-PR fields, so eligibility, the #4782 sticky
  exact-head ``FIX-NEEDED`` veto and the #4789 queue read-back see page 2+ unchanged;
* a page that still trips the limit degrades to a smaller page instead of reporting the
  repo unreadable, and only an exhausted ladder reaches ``summary.errors``.
"""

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
from coordination.merge_shepherd_pass import (  # noqa: E402
    ARMED_PR_PAGE_SIZE,
    ARMED_PULL_REQUESTS_PAGE_QUERY,
    GRAPHQL_NODE_LIMIT,
    OPEN_PR_MERGE_QUEUE_PAGE_SIZE,
    OPEN_PR_PAGE_BUDGET,
    OPEN_PR_PAGE_LADDER,
    OPEN_PR_PAGE_SIZE,
    OPEN_PRS_QUERY,
    PassConfig,
    connection_has_next_page,
    graphql_connection_node_count,
    graphql_nodes,
    is_graphql_resource_limit_error,
    is_repo_access_error,
    is_retryable_fetch_error,
    open_pr_page_query,
    open_pr_snapshot_query,
    run_merge_shepherd_pass,
    slimmer_page_size,
    stitch_connection_pages,
    summary_to_json,
)

#: Verbatim ``gh`` stderr replayed live from UpstreamDrift on 2026-11-29: gh prints one
#: line per rejected node, so the real message is this line hundreds of times.
RESOURCE_LIMIT = "gh: Resource limits for this query exceeded."
RESOURCE_LIMIT_STDERR = RESOURCE_LIMIT + ("\nResource limits for this query exceeded." * 202)
_ACCESS_DENIED = "gh: Resource not accessible by integration"
_GW = "gh: HTTP 502"

_MAIN_CONNECTION = re.compile(r"(?<!armedPullRequests: )pullRequests\(states: OPEN, first: (\d+)")


# --------------------------------------------------------------------------- snapshot


def test_snapshot_pages_the_open_pr_connection() -> None:
    """The 100-PR snapshot is what GitHub rejects; the outer connection must be slim."""
    assert _MAIN_CONNECTION.findall(OPEN_PRS_QUERY) == [str(OPEN_PR_PAGE_SIZE)]
    assert f"armedPullRequests: pullRequests(states: OPEN, first: {ARMED_PR_PAGE_SIZE}" in OPEN_PRS_QUERY
    assert OPEN_PR_PAGE_SIZE < ARMED_PR_PAGE_SIZE


def test_snapshot_open_pr_connection_exposes_a_cursor() -> None:
    """A paged connection has to report hasNextPage/endCursor or the driver cannot continue."""
    block = OPEN_PRS_QUERY.split(
        f"pullRequests(states: OPEN, first: {OPEN_PR_PAGE_SIZE}, orderBy: {{field: CREATED_AT, direction: ASC}})", 1
    )[1]
    block = block.split("nodes {", 1)[0]
    assert re.search(r"pageInfo\s*\{\s*hasNextPage\s+endCursor\s*\}", block), block


def test_queue_depth_connection_asks_for_one_row_only() -> None:
    """``queue_depth`` reads totalCount, so requesting 100 queue entries is pure budget."""
    assert re.search(
        rf"mergeQueue\s*\{{\s*entries\(first: {OPEN_PR_MERGE_QUEUE_PAGE_SIZE}\)\s*\{{\s*totalCount",
        OPEN_PRS_QUERY,
    ), OPEN_PRS_QUERY


def test_armed_connection_and_its_page_query_share_one_page_size() -> None:
    for query in (OPEN_PRS_QUERY, ARMED_PULL_REQUESTS_PAGE_QUERY):
        assert f"armedPullRequests: pullRequests(states: OPEN, first: {ARMED_PR_PAGE_SIZE}" in query


def test_module_constants_are_the_default_pages() -> None:
    assert open_pr_snapshot_query() == OPEN_PRS_QUERY
    assert "$after" not in OPEN_PRS_QUERY
    assert "$after" in open_pr_page_query()
    assert "$after" in ARMED_PULL_REQUESTS_PAGE_QUERY


@pytest.mark.parametrize("page_size", [0, -1, 101, 5000])
def test_builders_refuse_page_sizes_outside_githubs_connection(page_size: int) -> None:
    with pytest.raises(ValueError, match="page_size"):
        open_pr_snapshot_query(page_size)
    with pytest.raises(ValueError, match="page_size"):
        open_pr_page_query(page_size)


@pytest.mark.parametrize("page_size", sorted(set(OPEN_PR_PAGE_LADDER) | {ARMED_PR_PAGE_SIZE}))
def test_builder_keeps_every_page_size_inside_the_resource_budget(page_size: int) -> None:
    """Post: a built page charges fewer rows than the budget, whatever size the driver walks to."""
    snapshot = graphql_connection_node_count(open_pr_snapshot_query(page_size))
    follow = graphql_connection_node_count(open_pr_page_query(page_size))
    assert follow < snapshot
    if page_size in OPEN_PR_PAGE_LADDER:
        assert snapshot <= OPEN_PR_PAGE_BUDGET, f"first: {page_size} charges {snapshot:,} nodes"
    assert snapshot <= GRAPHQL_NODE_LIMIT


def test_page_budget_actually_protects_the_old_shape() -> None:
    """The budget must be below the rejected document, not merely below 500k."""
    assert graphql_connection_node_count(OPEN_PRS_QUERY) <= OPEN_PR_PAGE_BUDGET
    assert OPEN_PR_PAGE_BUDGET < graphql_connection_node_count(open_pr_snapshot_query(ARMED_PR_PAGE_SIZE))


def test_ladder_descends_to_a_page_that_cannot_overflow() -> None:
    assert OPEN_PR_PAGE_LADDER[0] == OPEN_PR_PAGE_SIZE
    assert list(OPEN_PR_PAGE_LADDER) == sorted(OPEN_PR_PAGE_LADDER, reverse=True)
    assert OPEN_PR_PAGE_LADDER[-1] == 5


# ------------------------------------------------------------------- fields per page


@pytest.mark.parametrize(
    "marker",
    [
        "number",
        "title",
        "isDraft",
        "mergeable",
        "mergeStateStatus",
        "reviewDecision",
        "headRefOid",
        "author { login }",
        "additions",
        "deletions",
        "labels(first: 30)",
        "files(first: 50)",
        "autoMergeRequest { enabledAt }",
        "mergeQueueEntry { position state enqueuedAt }",
        "commits(last: 20)",
        "statusCheckRollup { state }",
        "timelineItems(last: 20, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT])",
        "comments(last: 10)",
        "reviews(last: 10)",
        "submittedAt",
        "commit { oid }",
        "beforeCommit { oid }",
    ],
)
@pytest.mark.parametrize("builder", [open_pr_snapshot_query, open_pr_page_query])
def test_every_field_survives_onto_a_follow_up_page(builder: Any, marker: str) -> None:
    """Anti-drift: a paged snapshot must see the same evidence as the old single read.

    ``reviews``/``comments``/``commit { oid }`` carry the #4782 exact-head FIX-NEEDED and
    PASS markers; ``mergeQueueEntry { position state enqueuedAt }`` and ``timelineItems`` carry the #4789
    queue read-back. Dropping one from page 2+ would quietly mis-arm that PR.
    """
    assert marker in builder()


def test_snapshot_and_page_select_the_identical_node_body() -> None:
    """One selection, two headers — the two queries cannot drift apart."""
    from coordination.merge_shepherd_pass import _OPEN_PR_NODE_SELECTION

    assert _OPEN_PR_NODE_SELECTION in open_pr_snapshot_query(5)
    assert _OPEN_PR_NODE_SELECTION in open_pr_page_query(5)


# ------------------------------------------------------------------ error taxonomy


@pytest.mark.parametrize(
    "message",
    [RESOURCE_LIMIT, f"{RESOURCE_LIMIT}\n", RESOURCE_LIMIT_STDERR, "gh: resource LIMITS for this QUERY exceeded."],
)
def test_resource_limit_is_recognised(message: str) -> None:
    assert is_graphql_resource_limit_error(message) is True


@pytest.mark.parametrize(
    "message",
    [
        "",
        "graphql failed",
        _ACCESS_DENIED,
        _GW,
        "gh: HTTP 429: Too Many Requests",
        "armed_pull_requests_pagination_incomplete:missing_end_cursor",
        "Could not resolve to a Repository with the name 'D-sorganization/Tools_Private'.",
    ],
)
def test_resource_limit_is_not_confused_with_another_verdict(message: str) -> None:
    assert is_graphql_resource_limit_error(message) is False


def test_resource_limit_is_not_transport_weather() -> None:
    """Retrying the same oversized document 3x only wastes ~50s per attempt (#4547)."""
    assert is_retryable_fetch_error(RESOURCE_LIMIT_STDERR) is False
    assert is_repo_access_error(RESOURCE_LIMIT_STDERR) is False


def test_slimmer_page_size_walks_the_ladder() -> None:
    assert slimmer_page_size(RESOURCE_LIMIT, 25) == 10
    assert slimmer_page_size(RESOURCE_LIMIT, 10) == 5
    assert slimmer_page_size(RESOURCE_LIMIT, 5) is None
    assert slimmer_page_size(RESOURCE_LIMIT, 40) == 25


def test_slimmer_page_size_ignores_other_failures() -> None:
    assert slimmer_page_size(_GW, 25) is None
    assert slimmer_page_size("", 25) is None


def test_connection_helpers_are_page_agnostic() -> None:
    pages = [
        {"nodes": [{"number": 1}], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
        {"nodes": [{"number": 2}, {"number": 3}], "pageInfo": {"hasNextPage": False, "endCursor": None}},
    ]
    stitched = stitch_connection_pages(pages)
    assert [n["number"] for n in stitched["nodes"]] == [1, 2, 3]
    assert connection_has_next_page(pages[0]) == (True, "c1")
    assert connection_has_next_page(pages[1]) == (False, None)
    assert connection_has_next_page({"nodes": []}) == (False, None)


# ------------------------------------------------------------------------ the driver


def _open_page(nodes: list[dict[str, Any]], *, has_next: bool, cursor: str | None) -> dict[str, Any]:
    return {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}


def _snapshot_payload(prs: list[dict[str, Any]], *, has_next: bool, cursor: str | None) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "mergeQueue": {"entries": {"totalCount": 3}},
                "armedPullRequests": {"totalCount": 1, "nodes": [], "pageInfo": {"hasNextPage": False}},
                "pullRequests": _open_page(prs, has_next=has_next, cursor=cursor),
            }
        }
    }


def _page_payload(prs: list[dict[str, Any]], *, has_next: bool, cursor: str | None) -> dict[str, Any]:
    return {"data": {"repository": {"pullRequests": _open_page(prs, has_next=has_next, cursor=cursor)}}}


def _prs(*numbers: int) -> list[dict[str, Any]]:
    return [{"number": n, "autoMergeRequest": None} for n in numbers]


class _StubGh:
    """Serve canned gh responses keyed by the (page size, cursor) the code actually asked for."""

    def __init__(self, responses: dict[tuple[int, str | None], list[Any]]) -> None:
        self._responses = {key: list(rows) for key, rows in responses.items()}
        self.seen: list[tuple[int, str | None]] = []
        self.slept: list[float] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        query = next(part[len("query=") :] for part in cmd if part.startswith("query="))
        after = next((part[len("after=") :] for part in cmd if part.startswith("after=")), None)
        size = int(_MAIN_CONNECTION.findall(query)[0])
        key = (size, after)
        self.seen.append(key)
        rows = self._responses.get(key)
        if not rows:
            raise AssertionError(f"unexpected gh request for first={size} after={after!r}; seen {self.seen}")
        outcome = rows.pop(0) if len(rows) > 1 else rows[0]
        if isinstance(outcome, str):
            return subprocess.CompletedProcess(cmd, 1, "", outcome)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(outcome), "")

    def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def test_graphql_reads_every_open_pr_page() -> None:
    stub = _StubGh(
        {
            (25, None): [_snapshot_payload(_prs(1, 2), has_next=True, cursor="c1")],
            (25, "c1"): [_page_payload(_prs(3, 4), has_next=True, cursor="c2")],
            (25, "c2"): [_page_payload(_prs(5), has_next=False, cursor=None)],
        }
    )
    payload = msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)
    nodes, _, queue_depth = graphql_nodes(payload)
    assert [n["number"] for n in nodes] == [1, 2, 3, 4, 5]
    assert queue_depth == 3
    assert stub.seen == [(25, None), (25, "c1"), (25, "c2")]
    assert stub.slept == []


def test_graphql_degrades_page_one_and_rereads_it_slimmer() -> None:
    """A 25-PR page of the fleet's fattest PRs can still overflow; shrink, do not skip."""
    stub = _StubGh(
        {
            (25, None): [RESOURCE_LIMIT_STDERR],
            (10, None): [_snapshot_payload(_prs(1, 2), has_next=True, cursor="c1")],
            (10, "c1"): [_page_payload(_prs(3), has_next=False, cursor=None)],
        }
    )
    payload = msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)
    nodes, _, _ = graphql_nodes(payload)
    assert [n["number"] for n in nodes] == [1, 2, 3]
    assert stub.seen == [(25, None), (10, None), (10, "c1")]


def test_graphql_degrades_a_later_page_without_losing_the_earlier_ones() -> None:
    """Checkpointing (#4547): a shrunk page 2 continues from page 1's cursor, no re-read."""
    stub = _StubGh(
        {
            (25, None): [_snapshot_payload(_prs(1), has_next=True, cursor="c1")],
            (25, "c1"): [RESOURCE_LIMIT_STDERR],
            (10, "c1"): [_page_payload(_prs(2, 3), has_next=True, cursor="c2")],
            (10, "c2"): [_page_payload(_prs(4), has_next=False, cursor=None)],
        }
    )
    payload = msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)
    nodes, _, _ = graphql_nodes(payload)
    assert [n["number"] for n in nodes] == [1, 2, 3, 4]
    assert stub.seen == [(25, None), (25, "c1"), (10, "c1"), (10, "c2")]


def test_graphql_retries_a_transport_blip_on_the_same_page() -> None:
    stub = _StubGh(
        {
            (25, None): [_snapshot_payload(_prs(1), has_next=True, cursor="c1")],
            (25, "c1"): [_GW, _page_payload(_prs(2), has_next=False, cursor=None)],
        }
    )
    payload = msp._graphql(
        "D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep, attempts=2, backoff_sec=0.5
    )
    nodes, _, _ = graphql_nodes(payload)
    assert [n["number"] for n in nodes] == [1, 2]
    assert stub.seen.count((25, "c1")) == 2
    assert stub.slept == [0.5]


def test_graphql_fails_closed_when_a_follow_up_page_loses_its_cursor() -> None:
    stub = _StubGh(
        {
            (25, None): [_snapshot_payload(_prs(1), has_next=True, cursor="c1")],
            (25, "c1"): [_page_payload(_prs(2), has_next=True, cursor=None)],
        }
    )
    with pytest.raises(OSError, match="open_prs_pagination_incomplete"):
        msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)


def test_graphql_stops_at_the_page_cap_instead_of_looping_forever() -> None:
    from coordination.merge_shepherd_pass import OPEN_PR_MAX_PAGES

    stub = _StubGh(
        {
            (25, None): [_snapshot_payload(_prs(1), has_next=True, cursor="c1")],
            (25, "c1"): [_page_payload(_prs(2), has_next=True, cursor="c1")],
        }
    )
    with pytest.raises(OSError, match="open_prs_pagination_exceeded_pages"):
        msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)
    assert len(stub.seen) == OPEN_PR_MAX_PAGES


def test_graphql_reports_the_resource_limit_once_the_ladder_is_exhausted() -> None:
    """Fail closed with the original text so the repo lands in summary.errors, not silence."""
    stub = _StubGh(
        {
            (25, None): [RESOURCE_LIMIT_STDERR],
            (10, None): [RESOURCE_LIMIT_STDERR],
            (5, None): [RESOURCE_LIMIT_STDERR],
        }
    )
    with pytest.raises(OSError, match="Resource limits for this query exceeded"):
        msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)
    assert [size for size, _after in stub.seen] == list(OPEN_PR_PAGE_LADDER)


def test_graphql_does_not_degrade_an_access_denial() -> None:
    """A permission answer is definitive (#4547); shrinking pages would hide it three times."""
    stub = _StubGh({(25, None): [f"{_ACCESS_DENIED}\n{_ACCESS_DENIED}"]})
    with pytest.raises(OSError, match="Resource not accessible"):
        msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)
    assert len(stub.seen) == 1


def test_graphql_keeps_the_old_single_page_shape_when_nothing_follows() -> None:
    """A small repo must not pay a second request, and pageInfo-less stubs stay readable."""
    stub = _StubGh({(25, None): [_snapshot_payload(_prs(7, 8), has_next=False, cursor=None)]})
    payload = msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)
    nodes, _, _ = graphql_nodes(payload)
    assert [n["number"] for n in nodes] == [7, 8]
    assert len(stub.seen) == 1


def test_graphql_fails_closed_on_an_unreadable_first_page() -> None:
    """A garbage snapshot is a fetch error now, never an empty queue (#4779's polarity)."""
    stub = _StubGh({(25, None): [{"data": None}]})
    with pytest.raises(OSError, match="open_prs_pagination_incomplete:missing_repository"):
        msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=stub._sleep)


def test_page_walk_requires_a_page_size() -> None:
    with pytest.raises(ValueError, match="ladder"):
        msp._read_open_pr_pages("D-sorganization", "UpstreamDrift", ladder=())


# ---------------------------------------------------------------- per-repo isolation


def _config(**overrides: Any) -> PassConfig:
    config = PassConfig(live=False, sleep=lambda seconds: None, rng=lambda: 1.0)
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def test_resource_limit_on_one_repo_keeps_the_other_repos_planned() -> None:
    """The issue's acceptance shape: UpstreamDrift fails, the fleet sweep still reports."""
    from tests.unit.test_merge_shepherd_pass import _EMPTY_REPO_PAYLOAD

    def fetch(owner: str, name: str) -> dict[str, Any]:
        if name == "UpstreamDrift":
            raise OSError(RESOURCE_LIMIT_STDERR)
        return dict(_EMPTY_REPO_PAYLOAD)

    summary = run_merge_shepherd_pass(config=_config(fetch_attempts=1), fetch_graphql=fetch)
    payload = summary_to_json(summary)

    assert summary.errors == [f"D-sorganization/UpstreamDrift: {RESOURCE_LIMIT_STDERR}"]
    assert len(summary.scan_ledger) == len(summary.repos) + 1
    assert payload["coverage_status"] == "partial"
    assert [row["repo"] for row in payload["unreadable_repos"]] == ["D-sorganization/UpstreamDrift"]
    assert payload["unreadable_repos"][0]["outcome"] == "fetch_error"
    assert payload["armed"] == []
