"""Merge Shepherd scan budget: bounded pages/PRs, oldest-first, resume cursor.

The 2026-12-17 shepherd failures (14:05Z/16:05Z) as UpstreamDrift reached 61
open PRs: the per-repo walk had a page-count request cap but no PR-count cap,
no deterministic oldest-first order, and no resume cursor once the budget was
spent. These tests pin the bounded-scan contract.
"""

from __future__ import annotations

import json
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
    OPEN_PR_PAGE_SIZE,
    enrich_open_pr_nodes,  # noqa: E402
    graphql_nodes,
    open_pr_page_query,
    open_pr_snapshot_query,
)
from coordination.merge_shepherd_scan_budget import (  # noqa: E402
    DEFAULT_CHECK_RUN_PAGES_PER_SCAN,
    DEFAULT_CHECK_SUITE_PAGES_PER_SCAN,
    DEFAULT_SCAN_MAX_PAGES,
    DEFAULT_SCAN_MAX_PRS,
    CheckPageBudget,
    ScanBudgetState,
    sort_oldest_first,
)

_MAIN_CONNECTION = msp.__dict__.get("_MAIN_CONNECTION")


def _budget() -> ScanBudgetState:
    return ScanBudgetState(max_pages=2, max_prs=30)


# --------------------------------------------------------------------- budget


def test_defaults_cap_pages_and_prs_per_repo_scan() -> None:
    assert 1 <= DEFAULT_SCAN_MAX_PAGES <= 20
    assert 1 <= DEFAULT_SCAN_MAX_PRS <= DEFAULT_SCAN_MAX_PAGES * OPEN_PR_PAGE_SIZE


@pytest.mark.parametrize("kwargs", [{"max_pages": 0}, {"max_prs": 0}, {"max_pages": -1}, {"max_prs": "x"}])
def test_budget_rejects_non_positive_caps(kwargs: Any) -> None:
    with pytest.raises(ValueError):
        ScanBudgetState(**kwargs)


def test_budget_stops_mid_page_and_reports_last_admitted_cursor() -> None:
    state = _budget()
    page1 = [{"number": i} for i in range(25)]
    admitted = state.admit_page(page1, end_cursor="c1", has_next=True, node_cursors=[f"p1-{i}" for i in range(25)])
    assert len(admitted) == 25
    assert state.exhausted is False
    admitted2 = state.admit_page(
        [{"number": 100 + i} for i in range(25)],
        end_cursor="c2",
        has_next=True,
        node_cursors=[f"p2-{i}" for i in range(25)],
    )
    assert [n["number"] for n in admitted2] == [100, 101, 102, 103, 104]
    assert state.exhausted is True
    # Exact resume: cursor of last ADMITTED node (104 -> p2-4), not page end c2,
    # which would silently skip 105..124.
    assert state.resume_cursor() == "p2-4"
    assert state.pages_read == 2
    assert state.prs_seen == 30


def test_budget_final_page_mid_page_truncation_is_exhausted() -> None:
    state = ScanBudgetState(max_pages=20, max_prs=30)
    state.admit_page(
        [{"number": i} for i in range(25)], end_cursor="c1", has_next=True, node_cursors=[f"a{i}" for i in range(25)]
    )
    admitted = state.admit_page(
        [{"number": 100 + i} for i in range(25)],
        end_cursor=None,
        has_next=False,
        node_cursors=[f"b{i}" for i in range(25)],
    )
    assert len(admitted) == 5
    assert state.exhausted is True
    assert state.resume_cursor() == "b4"


def test_resumed_walk_zero_lost_zero_duplicate_incl_final_page() -> None:
    # Pages: 25 (has_next) + 25 final (has_next=False). Cap 30 splits page 2.
    pages: list[tuple[list[dict[str, Any]], list[str], str | None, bool]] = [
        ([{"number": i} for i in range(1, 26)], [f"n{i}" for i in range(1, 26)], "c1", True),
        ([{"number": i} for i in range(26, 51)], [f"n{i}" for i in range(26, 51)], None, False),
    ]

    def serve(after: str | None) -> tuple[list[dict[str, Any]], list[str], str | None, bool]:
        flat = [(int(n["number"]), cur) for nodes, curs, _, _ in pages for n, cur in zip(nodes, curs, strict=True)]
        start = 0 if after is None else next(i for i, (_, c) in enumerate(flat) if c == after) + 1
        remaining = flat[start:]
        nodes, curs = [n for n, _ in remaining[:25]], [c for _, c in remaining[:25]]
        has_next = len(remaining) > 25
        return [{"number": n} for n in nodes], curs, (curs[-1] if has_next else None), has_next

    seen: list[int] = []
    after: str | None = None
    for _segment in range(4):
        state = ScanBudgetState(max_pages=20, max_prs=30, start_cursor=after)
        while True:
            nodes, curs, end, has_next = serve(after)
            admitted = state.admit_page(nodes, end_cursor=end, has_next=has_next, node_cursors=curs)
            seen.extend(int(n["number"]) for n in admitted)
            if state.exhausted:
                after = state.resume_cursor()
                break
            if not has_next:
                break
            after = end
        else:  # pragma: no cover
            raise AssertionError("unbounded")
        if not state.exhausted:
            break
    assert seen == list(range(1, 51))
    assert len(seen) == len(set(seen)) == 50


def test_budget_exhausted_by_page_cap_even_under_pr_cap() -> None:
    state = ScanBudgetState(max_pages=1, max_prs=1000)
    state.admit_page([{"number": 1}], end_cursor="c1", has_next=True)
    assert state.exhausted is True
    assert state.resume_cursor() == "c1"


def test_budget_not_exhausted_when_scan_completes_at_cap() -> None:
    state = ScanBudgetState(max_pages=1, max_prs=1000)
    state.admit_page([{"number": 1}], end_cursor=None, has_next=False)
    assert state.exhausted is False
    assert state.resume_cursor() is None


# ------------------------------------------------------------------- ordering


def test_sort_oldest_first_is_deterministic() -> None:
    nodes = [
        {"number": 9, "createdAt": "2026-12-02T00:00:00Z"},
        {"number": 3, "createdAt": "2026-12-01T00:00:00Z"},
        {"number": 5, "createdAt": "2026-12-01T00:00:00Z"},
        {"number": 1},  # unknown age sorts last, never first
        {"number": 2, "createdAt": "2026-12-03T00:00:00Z"},
    ]
    ordered = sort_oldest_first(nodes)
    assert [n["number"] for n in ordered] == [3, 5, 9, 2, 1]


def test_queries_request_oldest_first_order() -> None:
    for query in (open_pr_snapshot_query(), open_pr_page_query()):
        assert "orderBy: {field: CREATED_AT, direction: ASC}" in query


# ------------------------------------------------------------------ the driver


def _stub(responses: dict[tuple[int, str | None], list[Any]]) -> Any:
    import re

    conn = re.compile(r"(?<!armedPullRequests: )pullRequests\(states: OPEN, first: (\d+)")
    buckets = {k: list(v) for k, v in responses.items()}
    seen: list[tuple[int, str | None]] = []

    def call(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        query = next(p[len("query=") :] for p in cmd if p.startswith("query="))
        after = next((p[len("after=") :] for p in cmd if p.startswith("after=")), None)
        size = int(conn.findall(query)[0])
        seen.append((size, after))
        rows = buckets.get((size, after))
        if not rows:
            raise AssertionError(f"unexpected gh request first={size} after={after!r}; seen={seen}")
        outcome = rows.pop(0) if len(rows) > 1 else rows[0]
        if isinstance(outcome, str):
            return subprocess.CompletedProcess(cmd, 1, "", outcome)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(outcome), "")

    call.seen = seen  # type: ignore[attr-defined]
    return call


def _page(prs: list[dict[str, Any]], *, has_next: bool, cursor: str | None) -> dict[str, Any]:
    return {"nodes": prs, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}


def _snapshot(prs: list[dict[str, Any]], *, has_next: bool, cursor: str | None) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "mergeQueue": {"entries": {"totalCount": 0}},
                "armedPullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                "pullRequests": _page(prs, has_next=has_next, cursor=cursor),
            }
        }
    }


def _page_payload(prs: list[dict[str, Any]], *, has_next: bool, cursor: str | None) -> dict[str, Any]:
    return {"data": {"repository": {"pullRequests": _page(prs, has_next=has_next, cursor=cursor)}}}


def _prs(start: int, count: int) -> list[dict[str, Any]]:
    return [
        {"number": start + i, "createdAt": f"2026-12-{(start + i) % 28 + 1:02d}T00:00:00Z", "autoMergeRequest": None}
        for i in range(count)
    ]


def test_walk_fails_closed_with_no_partial_pages_when_pr_budget_spent() -> None:
    # No resumption in production: exhausting the budget raises before any
    # page is returned, so no eligibility decision can use partial data.
    stub = _stub(
        {
            (25, None): [_snapshot(_prs(1, 25), has_next=True, cursor="c1")],
            (25, "c1"): [_page_payload(_prs(26, 25), has_next=True, cursor="c2")],
        }
    )
    with pytest.raises(OSError, match=r"scan_budget_exhausted.*prs=30"):
        msp._read_open_pr_pages(
            "D-sorganization",
            "UpstreamDrift",
            runner=stub,
            sleep=lambda s: None,
            scan_max_prs=30,
            scan_max_pages=20,
        )
    assert stub.seen == [(25, None), (25, "c1")]


def test_walk_fails_closed_on_final_page_mid_page_truncation() -> None:
    stub = _stub(
        {
            (25, None): [_snapshot(_prs(1, 25), has_next=True, cursor="c1")],
            (25, "c1"): [_page_payload(_prs(26, 25), has_next=False, cursor=None)],
        }
    )
    with pytest.raises(OSError, match=r"scan_budget_exhausted.*prs=30"):
        msp._read_open_pr_pages(
            "D-sorganization",
            "UpstreamDrift",
            runner=stub,
            sleep=lambda s: None,
            scan_max_prs=30,
            scan_max_pages=20,
        )


def test_graphql_returns_oldest_first_across_pages() -> None:
    shuffled = [
        {"number": 2, "createdAt": "2026-12-02T00:00:00Z", "autoMergeRequest": None},
        {"number": 1, "createdAt": "2026-12-01T00:00:00Z", "autoMergeRequest": None},
    ]
    stub = _stub(
        {
            (25, None): [_snapshot(shuffled, has_next=True, cursor="c1")],
            (25, "c1"): [
                _page_payload(
                    [{"number": 3, "createdAt": "2026-11-30T00:00:00Z", "autoMergeRequest": None}],
                    has_next=False,
                    cursor=None,
                )
            ],
        }
    )
    payload = msp._graphql("D-sorganization", "UpstreamDrift", runner=stub, sleep=lambda s: None)
    nodes, _, _ = graphql_nodes(payload)
    assert [n["number"] for n in nodes] == [3, 1, 2]


# ------------------------------------------------------------- check-run pages


def _removal_node(number: int, *, total_runs: int = 60) -> dict[str, Any]:
    """One PR node whose removal suite carries ``total_runs`` runs (3 pages of 20)."""
    runs = [{"name": f"run-{i}", "conclusion": "SUCCESS"} for i in range(20)]
    return {
        "number": number,
        "timelineItems": {
            "nodes": [
                {
                    "createdAt": "2026-12-01T00:00:00Z",
                    "reason": "QUEUE",
                    "beforeCommit": {
                        "oid": f"oid-{number}",
                        "checkSuites": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "id": f"suite-{number}",
                                    "conclusion": "SUCCESS",
                                    "workflowRun": {"event": "merge_group", "databaseId": number},
                                    "checkRuns": {
                                        "totalCount": total_runs,
                                        "pageInfo": {"hasNextPage": True, "endCursor": f"r{number}-0"},
                                        "nodes": runs,
                                    },
                                }
                            ],
                        },
                    },
                }
            ]
        },
    }


def _run_page_fetcher(calls: list[tuple[str, str]]) -> Any:
    def fetch(suite_id: str, cursor: str) -> dict[str, Any]:
        calls.append((suite_id, cursor))
        number = int(suite_id.rsplit("-", 1)[1])
        step = int(cursor.rsplit("-", 1)[1])  # 0 -> page 2, 1 -> page 3 (final)
        start = 20 * (step + 1)
        count = min(20, 60 - start)
        has_next = start + count < 60
        return {
            "totalCount": 60,
            "pageInfo": {"hasNextPage": has_next, "endCursor": (f"r{number}-{step + 1}" if has_next else None)},
            "nodes": [{"name": f"run-{i}", "conclusion": "SUCCESS"} for i in range(start, start + count)],
        }

    return fetch


def _enriched_runs(node: Any) -> tuple[int, bool]:
    suite = node["timelineItems"]["nodes"][0]["beforeCommit"]["checkSuites"]["nodes"][0]
    return len(suite["checkRuns"]["nodes"]), bool(suite["checkRuns"]["pageInfo"]["hasNextPage"])


def test_check_page_replay_full_coverage_within_default_budget() -> None:
    # Representative UD-shaped workload: 12 PRs, each one merge-group suite
    # needing 2 extra run pages (60 runs). 24 run pages <= default cap.
    assert DEFAULT_CHECK_RUN_PAGES_PER_SCAN >= 24
    assert DEFAULT_CHECK_SUITE_PAGES_PER_SCAN >= 1
    calls: list[tuple[str, str]] = []
    nodes = [_removal_node(n) for n in range(1, 13)]
    enriched = enrich_open_pr_nodes(
        nodes,
        fetch_checks=lambda pr: [],  # snapshot removal already carries suites below
        fetch_suite_page=lambda oid, cur: {},
        fetch_run_page=_run_page_fetcher(calls),
        check_page_budget=CheckPageBudget(),
        max_run_pages_per_pr=10,
        max_suite_pages_per_pr=10,
    )
    # fetch_checks returned no detail events, so attach_removal_checks keeps
    # snapshot suites; run paging must still complete every suite.
    assert len(calls) == 24
    for node in enriched:
        count, has_next = _enriched_runs(node)
        assert count == 60
        assert has_next is False


def test_check_page_budget_spent_fails_closed_per_pr_without_extra_requests() -> None:
    calls: list[tuple[str, str]] = []
    nodes = [_removal_node(n) for n in range(1, 13)]
    enriched = enrich_open_pr_nodes(
        nodes,
        fetch_checks=lambda pr: [],
        fetch_suite_page=lambda oid, cur: {},
        fetch_run_page=_run_page_fetcher(calls),
        check_page_budget=CheckPageBudget(max_run_pages=10, max_suite_pages=10),
        max_run_pages_per_pr=10,
        max_suite_pages_per_pr=10,
    )
    assert len(calls) == 10  # budget spent: no further GraphQL pages issued
    complete = [_enriched_runs(n) for n in enriched]
    assert complete[:5] == [(60, False)] * 5
    assert all(has_next for _, has_next in complete[5:])  # truncated -> fail closed


def test_check_page_per_pr_cap_bounds_a_single_pr() -> None:
    calls: list[tuple[str, str]] = []
    enriched = enrich_open_pr_nodes(
        [_removal_node(1)],
        fetch_checks=lambda pr: [],
        fetch_suite_page=lambda oid, cur: {},
        fetch_run_page=_run_page_fetcher(calls),
        check_page_budget=CheckPageBudget(max_run_pages=100, max_suite_pages=100),
        max_run_pages_per_pr=1,
        max_suite_pages_per_pr=10,
    )
    assert len(calls) == 1
    assert _enriched_runs(enriched[0]) == (40, True)
