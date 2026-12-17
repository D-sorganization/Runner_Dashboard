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
    graphql_nodes,
    open_pr_page_query,
    open_pr_snapshot_query,
)
from coordination.merge_shepherd_scan_budget import (  # noqa: E402
    DEFAULT_SCAN_MAX_PAGES,
    DEFAULT_SCAN_MAX_PRS,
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


def test_budget_stops_mid_page_and_reports_resume_cursor() -> None:
    state = _budget()
    page1 = [{"number": i} for i in range(25)]
    admitted = state.admit_page(page1, end_cursor="c1", has_next=True)
    assert len(admitted) == 25
    assert state.exhausted is False
    admitted2 = state.admit_page([{"number": 100 + i} for i in range(25)], end_cursor="c2", has_next=True)
    assert [n["number"] for n in admitted2] == [100, 101, 102, 103, 104]
    assert state.exhausted is True
    assert state.resume_cursor() == "c2"
    assert state.pages_read == 2
    assert state.prs_seen == 30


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


def test_walk_fails_closed_with_resume_cursor_when_pr_budget_spent() -> None:
    stub = _stub(
        {
            (25, None): [_snapshot(_prs(1, 25), has_next=True, cursor="c1")],
            (25, "c1"): [_page_payload(_prs(26, 25), has_next=True, cursor="c2")],
        }
    )
    with pytest.raises(OSError, match=r"scan_budget_exhausted.*resume_after=c2.*prs=30"):
        msp._read_open_pr_pages(
            "D-sorganization",
            "UpstreamDrift",
            runner=stub,
            sleep=lambda s: None,
            scan_max_prs=30,
            scan_max_pages=20,
        )
    assert stub.seen == [(25, None), (25, "c1")]


def test_walk_resumes_from_cursor_on_first_request() -> None:
    stub = _stub({(25, "c2"): [_page_payload(_prs(51, 2), has_next=False, cursor=None)]})
    pages, _first = msp._read_open_pr_pages(
        "D-sorganization",
        "UpstreamDrift",
        runner=stub,
        sleep=lambda s: None,
        scan_resume_after="c2",
    )
    assert stub.seen == [(25, "c2")]
    assert [n["number"] for n in pages[0]["nodes"]] == [51, 52]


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
