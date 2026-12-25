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
    COVERAGE_PARTIAL,
    OPEN_PR_PAGE_SIZE,
    CheckRetrievalProfile,
    PassConfig,
    enrich_open_pr_nodes,  # noqa: E402
    graphql_nodes,
    open_pr_page_query,
    open_pr_snapshot_query,
    run_merge_shepherd_pass,
    summary_to_json,
)
from coordination.merge_shepherd_scan_budget import (  # noqa: E402
    DEFAULT_CHECK_RUN_PAGES_PER_SCAN,
    DEFAULT_CHECK_SUITE_PAGES_PER_SCAN,
    DEFAULT_SCAN_MAX_PAGES,
    DEFAULT_SCAN_MAX_PRS,
    CheckPageBudget,
    ScanBudgetState,
    check_pages_per_pr,
    check_run_pages_per_scan,
    check_suite_pages_per_scan,
    scan_max_pages,
    scan_max_prs,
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


class _StubRunner:
    """Callable test stub recording GraphQL page requests without type: ignore."""

    def __init__(self, responses: dict[tuple[int, str | None], list[Any]]) -> None:
        import re

        self._conn = re.compile(r"(?<!armedPullRequests: )pullRequests\(states: OPEN, first: (\d+)")
        self._buckets = {k: list(v) for k, v in responses.items()}
        self.seen: list[tuple[int, str | None]] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        query = next(p[len("query=") :] for p in cmd if p.startswith("query="))
        after = next((p[len("after=") :] for p in cmd if p.startswith("after=")), None)
        size = int(self._conn.findall(query)[0])
        self.seen.append((size, after))
        rows = self._buckets.get((size, after))
        if not rows:
            raise AssertionError(f"unexpected gh request first={size} after={after!r}; seen={self.seen}")
        outcome = rows.pop(0) if len(rows) > 1 else rows[0]
        if isinstance(outcome, str):
            return subprocess.CompletedProcess(cmd, 1, "", outcome)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(outcome), "")


def _stub(responses: dict[tuple[int, str | None], list[Any]]) -> _StubRunner:
    return _StubRunner(responses)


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


def test_defaults_cover_main_ceiling_and_support_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    assert DEFAULT_SCAN_MAX_PRS >= DEFAULT_SCAN_MAX_PAGES * OPEN_PR_PAGE_SIZE
    assert scan_max_pages() == DEFAULT_SCAN_MAX_PAGES
    assert scan_max_prs() == DEFAULT_SCAN_MAX_PRS
    assert check_run_pages_per_scan() == DEFAULT_CHECK_RUN_PAGES_PER_SCAN
    assert check_suite_pages_per_scan() == DEFAULT_CHECK_SUITE_PAGES_PER_SCAN
    assert check_pages_per_pr() > 0

    monkeypatch.setenv("MERGE_SHEPHERD_SCAN_MAX_PAGES", "12")
    monkeypatch.setenv("MERGE_SHEPHERD_SCAN_MAX_PRS", "250")
    monkeypatch.setenv("MERGE_SHEPHERD_CHECK_RUN_PAGES_PER_SCAN", "30")
    monkeypatch.setenv("MERGE_SHEPHERD_CHECK_SUITE_PAGES_PER_SCAN", "40")
    monkeypatch.setenv("MERGE_SHEPHERD_CHECK_PAGES_PER_PR", "5")
    assert scan_max_pages() == 12
    assert scan_max_prs() == 250
    assert check_run_pages_per_scan() == 30
    assert check_suite_pages_per_scan() == 40
    assert check_pages_per_pr() == 5

    monkeypatch.setenv("MERGE_SHEPHERD_SCAN_MAX_PRS", "0")
    with pytest.raises(ValueError):
        scan_max_prs()


def test_admit_page_ignores_null_nodes_without_reporting_exhaustion() -> None:
    state = ScanBudgetState(max_pages=5, max_prs=10)
    raw_nodes: list[Any] = [{"number": 1}, None, {"number": 2}]
    admitted = state.admit_page(raw_nodes, end_cursor="c1", has_next=False)
    assert [n["number"] for n in admitted] == [1, 2]
    assert state.prs_seen == 2
    assert state.exhausted is False


def test_check_page_budget_allows_none_for_unbounded_per_pr() -> None:
    budget = CheckPageBudget(max_run_pages=None, max_suite_pages=None)
    assert budget.run_exhausted is False
    assert budget.suite_exhausted is False
    for _ in range(5):
        assert budget.admit_run() is True
        assert budget.admit_suite() is True


def test_read_open_pr_pages_uses_tight_request_bound() -> None:
    stub = _stub(
        {
            (25, None): ["Resource limits for this query exceeded"],
            (10, None): ["Resource limits for this query exceeded"],
            (5, None): [_snapshot(_prs(1, 5), has_next=True, cursor="c1")],
            (5, "c1"): [_page_payload(_prs(6, 5), has_next=True, cursor="c2")],
        }
    )
    # max_pages=2, ladder len=3 -> tight bound is 2 + 3 - 1 = 4 requests (not 2 * 3 = 6).
    with pytest.raises(OSError, match="open_prs_pagination_exceeded_pages"):
        msp._read_open_pr_pages("D-sorganization", "Runner_Dashboard", runner=stub, attempts=1, scan_max_pages=2)
    assert len(stub.seen) == 4


def test_enrich_records_budget_skipped_prs_in_check_retrieval_ledger() -> None:
    calls: list[tuple[str, str]] = []
    profile = CheckRetrievalProfile()
    nodes = [_removal_node(1), _removal_node(2)]
    enrich_open_pr_nodes(
        nodes,
        fetch_checks=lambda pr: [],
        fetch_suite_page=lambda oid, cur: {},
        fetch_run_page=_run_page_fetcher(calls),
        check_page_budget=CheckPageBudget(max_run_pages=2, max_suite_pages=2),
        max_run_pages_per_pr=10,
        max_suite_pages_per_pr=10,
        on_budget_skip=profile.record_budget_skip,
    )
    report = profile.as_dict()
    assert report["budget_skipped_prs"] == [2]


# ------------------------------------------------- shared-commit page reuse
#: One removal stamp every node in the reuse cases shares, so
#: :func:`attach_removal_checks` joins the per-PR read to the snapshot event.
_REMOVED_AT = "2026-12-01T00:00:00Z"


def _merge_group_suite(
    suite_id: str,
    *,
    runs: int = 0,
    runs_next: bool = False,
) -> dict[str, Any]:
    """One merge-group suite, optionally with an unread later check-run page."""
    check_runs: dict[str, Any] = {"pageInfo": {"hasNextPage": False}, "nodes": []}
    if runs:
        check_runs = {
            "totalCount": runs,
            "pageInfo": {"hasNextPage": runs_next, "endCursor": "r0" if runs_next else None},
            "nodes": [{"name": f"run-{i}", "conclusion": "SUCCESS"} for i in range(min(20, runs))],
        }
    return {
        "id": suite_id,
        "conclusion": "SUCCESS",
        "workflowRun": {"event": "merge_group", "databaseId": 1},
        "checkRuns": check_runs,
    }


def _shared_commit_removal(
    oid: str,
    *,
    suites_next: bool = True,
    runs: int = 0,
    runs_next: bool = False,
) -> dict[str, Any]:
    """One queue removal of ``oid`` whose check-suite connection may carry a later page."""
    return {
        "createdAt": _REMOVED_AT,
        "reason": "QUEUE",
        "beforeCommit": {
            "oid": oid,
            "checkSuites": {
                "pageInfo": {"hasNextPage": suites_next, "endCursor": "suite-2" if suites_next else None},
                "nodes": [_merge_group_suite("suite-9", runs=runs, runs_next=runs_next)],
            },
        },
    }


def _removal_pr(
    number: int,
    event: dict[str, Any],
    *,
    draft: bool = False,
    review_decision: str = "",
    merge_state_status: str = "",
    labels: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "number": number,
        "isDraft": draft,
        "reviewDecision": review_decision,
        "mergeStateStatus": merge_state_status,
        "labels": {"nodes": [{"name": label} for label in labels]},
        "createdAt": f"2026-12-01T00:00:{number:02d}Z",
        "timelineItems": {"nodes": [event]},
    }


def _stitched_suites(node: Any) -> dict[str, Any]:
    return node["timelineItems"]["nodes"][0]["beforeCommit"]["checkSuites"]


def test_two_prs_sharing_a_merge_group_commit_read_one_suite_page() -> None:
    """#5312: a suite page is addressed by (oid, cursor), so a second PR re-reading it is waste."""
    shared = "s" * 40
    calls: list[tuple[str, str]] = []

    def fetch_suite(oid: str, cursor: str) -> dict[str, Any]:
        calls.append((oid, cursor))
        return {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [_merge_group_suite("suite-later")]}

    event = _shared_commit_removal(shared)
    budget = CheckPageBudget()
    enriched = enrich_open_pr_nodes(
        [_removal_pr(1, event), _removal_pr(2, event)],
        fetch_checks=lambda pr: [event],
        fetch_suite_page=fetch_suite,
        check_page_budget=budget,
        max_suite_pages_per_pr=10,
        max_run_pages_per_pr=10,
    )
    assert calls == [(shared, "suite-2")]
    assert budget.suite_pages_used == 1
    for node in enriched:
        suites = _stitched_suites(node)
        assert [suite["id"] for suite in suites["nodes"]] == ["suite-9", "suite-later"]
        assert suites["pageInfo"]["hasNextPage"] is False


def test_two_prs_sharing_a_merge_group_suite_read_one_run_page() -> None:
    """#5312: the same suite id and cursor is the same run page, whichever PR asks for it."""
    shared = "s" * 40
    calls: list[tuple[str, str]] = []

    def fetch_run(suite_id: str, cursor: str) -> dict[str, Any]:
        calls.append((suite_id, cursor))
        return {
            "totalCount": 40,
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [{"name": f"run-{i}", "conclusion": "SUCCESS"} for i in range(20, 40)],
        }

    event = _shared_commit_removal(shared, suites_next=False, runs=40, runs_next=True)
    budget = CheckPageBudget()
    enriched = enrich_open_pr_nodes(
        [_removal_pr(1, event), _removal_pr(2, event)],
        fetch_checks=lambda pr: [event],
        fetch_suite_page=lambda oid, cur: {},
        fetch_run_page=fetch_run,
        check_page_budget=budget,
        max_suite_pages_per_pr=10,
        max_run_pages_per_pr=10,
    )
    assert calls == [("suite-9", "r0")]
    assert budget.run_pages_used == 1
    for node in enriched:
        runs = _stitched_suites(node)["nodes"][0]["checkRuns"]
        assert len(runs["nodes"]) == 40
        assert runs["pageInfo"]["hasNextPage"] is False


def test_a_draft_pr_keeps_its_first_page_without_walking_later_pages() -> None:
    """#5312: neither planner reads a draft PR, so its later check pages buy no verdict."""
    calls: list[str] = []

    def fetch_suite(oid: str, cursor: str) -> dict[str, Any]:
        calls.append(oid)
        return {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [_merge_group_suite("suite-later")]}

    draft_event = _shared_commit_removal("d" * 40)
    ready_event = _shared_commit_removal("r" * 40)
    enriched = enrich_open_pr_nodes(
        [_removal_pr(1, draft_event, draft=True), _removal_pr(2, ready_event)],
        fetch_checks=lambda pr: [draft_event if pr == 1 else ready_event],
        fetch_suite_page=fetch_suite,
        check_page_budget=CheckPageBudget(),
        max_suite_pages_per_pr=10,
        max_run_pages_per_pr=10,
    )
    assert calls == ["r" * 40]
    assert _stitched_suites(enriched[0])["pageInfo"]["hasNextPage"] is True  # still fails closed
    assert [suite["id"] for suite in _stitched_suites(enriched[1])["nodes"]] == ["suite-9", "suite-later"]


@pytest.mark.parametrize(
    "terminal_kwargs",
    [
        {"review_decision": "CHANGES_REQUESTED"},
        {"labels": ("do-not-merge",)},
    ],
)
def test_a_terminal_pr_keeps_its_first_page_without_walking_later_pages(terminal_kwargs: dict[str, Any]) -> None:
    """#5312 scope 2: hold / changes-requested PRs buy no verdict from later check pages."""
    calls: list[str] = []

    def fetch_suite(oid: str, cursor: str) -> dict[str, Any]:
        calls.append(oid)
        return {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [_merge_group_suite("suite-later")]}

    terminal_event = _shared_commit_removal("t" * 40)
    ready_event = _shared_commit_removal("r" * 40)
    enriched = enrich_open_pr_nodes(
        [_removal_pr(1, terminal_event, **terminal_kwargs), _removal_pr(2, ready_event)],
        fetch_checks=lambda pr: [terminal_event if pr == 1 else ready_event],
        fetch_suite_page=fetch_suite,
        check_page_budget=CheckPageBudget(),
        max_suite_pages_per_pr=10,
        max_run_pages_per_pr=10,
    )
    assert calls == ["r" * 40]
    assert _stitched_suites(enriched[0])["pageInfo"]["hasNextPage"] is True  # still fails closed
    assert [suite["id"] for suite in _stitched_suites(enriched[1])["nodes"]] == ["suite-9", "suite-later"]


def test_superseded_change_requests_still_walk_later_check_pages() -> None:
    """#4852: change requests only on older heads stay armable, so the removal verdict needs the walk."""
    calls: list[str] = []

    def fetch_suite(oid: str, cursor: str) -> dict[str, Any]:
        calls.append(oid)
        return {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [_merge_group_suite("suite-later")]}

    event = _shared_commit_removal("s" * 40)
    node = _removal_pr(1, event, review_decision="CHANGES_REQUESTED")
    node["headRefOid"] = "a" * 40
    node["reviews"] = {
        "totalCount": 1,
        "pageInfo": {"hasPreviousPage": False, "hasNextPage": False},
        "nodes": [{"state": "CHANGES_REQUESTED", "commit": {"oid": "b" * 40}}],
    }
    enriched = enrich_open_pr_nodes(
        [node],
        fetch_checks=lambda pr: [event],
        fetch_suite_page=fetch_suite,
        check_page_budget=CheckPageBudget(),
        max_suite_pages_per_pr=10,
        max_run_pages_per_pr=10,
    )
    assert calls == ["s" * 40]
    assert [suite["id"] for suite in _stitched_suites(enriched[0])["nodes"]] == ["suite-9", "suite-later"]


def test_a_blocked_pr_still_walks_later_check_pages() -> None:
    """BLOCKED (failing/pending checks) is not terminal: its removal verdict needs the walk."""
    calls: list[str] = []

    def fetch_suite(oid: str, cursor: str) -> dict[str, Any]:
        calls.append(oid)
        return {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [_merge_group_suite("suite-later")]}

    blocked_event = _shared_commit_removal("b" * 40)
    enriched = enrich_open_pr_nodes(
        [_removal_pr(1, blocked_event, merge_state_status="BLOCKED")],
        fetch_checks=lambda pr: [blocked_event],
        fetch_suite_page=fetch_suite,
        check_page_budget=CheckPageBudget(),
        max_suite_pages_per_pr=10,
        max_run_pages_per_pr=10,
    )
    assert calls == ["b" * 40]
    assert [suite["id"] for suite in _stitched_suites(enriched[0])["nodes"]] == ["suite-9", "suite-later"]


def test_a_failed_run_page_is_not_cached_for_the_rest_of_the_scan() -> None:
    """#5313 review: ``fetch_run_page`` returns ``{}`` on a failed read, so caching it poisons the shared suite."""
    shared = "s" * 40
    calls: list[tuple[str, str]] = []

    def fetch_run(suite_id: str, cursor: str) -> dict[str, Any]:
        calls.append((suite_id, cursor))
        if len(calls) == 1:
            return {}
        return {
            "totalCount": 40,
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [{"name": f"run-{i}", "conclusion": "SUCCESS"} for i in range(20, 40)],
        }

    event = _shared_commit_removal(shared, suites_next=False, runs=40, runs_next=True)
    enriched = enrich_open_pr_nodes(
        [_removal_pr(1, event), _removal_pr(2, event)],
        fetch_checks=lambda pr: [event],
        fetch_suite_page=lambda oid, cur: {},
        fetch_run_page=fetch_run,
        check_page_budget=CheckPageBudget(),
        max_suite_pages_per_pr=10,
        max_run_pages_per_pr=10,
    )
    assert calls == [("suite-9", "r0"), ("suite-9", "r0")]
    first_runs = _stitched_suites(enriched[0])["nodes"][0]["checkRuns"]
    assert len(first_runs["nodes"]) == 20
    assert first_runs["pageInfo"]["hasNextPage"] is True  # failed read stays fail-closed
    second_runs = _stitched_suites(enriched[1])["nodes"][0]["checkRuns"]
    assert len(second_runs["nodes"]) == 40
    assert second_runs["pageInfo"]["hasNextPage"] is False


def test_two_later_suite_pages_are_keyed_by_cursor_not_oid_only() -> None:
    """#5313 review: the cache key is (oid, cursor); an oid-only key would stitch the terminal page over page 2."""
    shared = "s" * 40
    calls: list[tuple[str, str]] = []
    pages = {
        (shared, "suite-2"): {
            "pageInfo": {"hasNextPage": True, "endCursor": "suite-3"},
            "nodes": [_merge_group_suite("suite-later-1")],
        },
        (shared, "suite-3"): {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [_merge_group_suite("suite-later-2")],
        },
    }

    def fetch_suite(oid: str, cursor: str) -> dict[str, Any]:
        calls.append((oid, cursor))
        return pages[(oid, cursor)]

    event = _shared_commit_removal(shared)
    enriched = enrich_open_pr_nodes(
        [_removal_pr(1, event), _removal_pr(2, event)],
        fetch_checks=lambda pr: [event],
        fetch_suite_page=fetch_suite,
        check_page_budget=CheckPageBudget(),
        max_suite_pages_per_pr=10,
        max_run_pages_per_pr=10,
    )
    assert calls == [(shared, "suite-2"), (shared, "suite-3")]
    for node in enriched:
        suites = _stitched_suites(node)
        assert [suite["id"] for suite in suites["nodes"]] == ["suite-9", "suite-later-1", "suite-later-2"]
        assert suites["pageInfo"]["hasNextPage"] is False


def test_scan_budget_exhausted_records_distinct_ledger_outcome_and_partial_coverage(tmp_path: Path) -> None:
    from coordination.merge_shepherd_pass import SCAN_BUDGET_EXHAUSTED

    def fetch(owner: str, repo: str) -> dict[str, Any]:
        if repo == "UpstreamDrift":
            raise OSError("open_prs_scan_budget_exhausted:pages=20:prs=500")
        return {
            "repository": {
                "mergeQueue": {"entries": {"totalCount": 0}},
                "armedPullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                "pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            }
        }

    summary = run_merge_shepherd_pass(
        config=PassConfig(live=False, dry_run=True, repo_root=tmp_path, fetch_attempts=1),
        fetch_graphql=fetch,
    )
    rows = {row["repo"]: row for row in summary.scan_ledger}
    assert rows["D-sorganization/UpstreamDrift"]["outcome"] == SCAN_BUDGET_EXHAUSTED
    assert "open_prs_scan_budget_exhausted" in rows["D-sorganization/UpstreamDrift"]["reason"]
    assert summary_to_json(summary)["coverage_status"] == COVERAGE_PARTIAL


def test_system_utils_net_io_counters_none_reports_none(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import system_utils

    monkeypatch.setattr(system_utils.psutil, "net_io_counters", lambda: None)

    metrics = asyncio.run(system_utils.get_system_metrics_snapshot())
    assert metrics["network"]["bytes_sent"] is None
    assert metrics["network"]["bytes_recv"] is None
    assert metrics["network"]["packets_sent"] is None
    assert metrics["network"]["packets_recv"] is None


def test_read_open_pr_pages_null_node_at_page_cap_reports_exceeded_pages() -> None:
    """A null node on a page that hits max_pages must not mislabel as scan_budget_exhausted."""
    stub = _stub(
        {
            (25, None): [_snapshot([{"number": 1}, None], has_next=True, cursor="c1")],
        }
    )
    with pytest.raises(OSError, match="open_prs_pagination_exceeded_pages:1:prs=1"):
        msp._read_open_pr_pages(
            "D-sorganization",
            "Runner_Dashboard",
            runner=stub,
            attempts=1,
            scan_max_pages=1,
            scan_max_prs=10,
        )


def test_main_validates_budget_env_overrides_before_scanning_any_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Invalid budget env overrides fail loudly at pass start before run_merge_shepherd_pass."""
    calls: list[str] = []

    def fail_if_called(**kwargs: Any) -> Any:
        calls.append("run_merge_shepherd_pass")
        raise AssertionError("run_merge_shepherd_pass must not run when budget env override is invalid")

    monkeypatch.setenv("MERGE_SHEPHERD_SCAN_MAX_PAGES", "not-an-int")
    monkeypatch.setattr(msp, "run_merge_shepherd_pass", fail_if_called)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **kw: None)

    with pytest.raises(ValueError, match="MERGE_SHEPHERD_SCAN_MAX_PAGES"):
        msp.main(["--repo-root", str(tmp_path), "--dry-run"])
    assert calls == []


def test_large_repo_scan_does_not_exhaust_next_repo_and_incomplete_snapshot_cannot_arm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A large repo exhausting its scan budget must not starve the next repo or authorize queue changes."""
    from coordination.merge_shepherd_pass import SCAN_BUDGET_EXHAUSTED, SCAN_SCANNED

    monkeypatch.setenv("MERGE_SHEPHERD_SCAN_MAX_PRS", "2")
    monkeypatch.setenv("MERGE_SHEPHERD_CHECK_RUN_PAGES_PER_SCAN", "1")
    monkeypatch.setenv("MERGE_SHEPHERD_CHECK_SUITE_PAGES_PER_SCAN", "1")

    eligible_node = {
        "number": 101,
        "title": "feat: eligible PR",
        "isDraft": False,
        "createdAt": "2026-12-01T00:00:00Z",
        "url": "https://github.com/D-sorganization/UpstreamDrift/pull/101",
        "headRefOid": "abc123",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "autoMergeRequest": None,
        "labels": {"nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": "abc123",
                        "statusCheckRollup": {
                            "contexts": {
                                "pageInfo": {"hasNextPage": False},
                                "nodes": [
                                    {
                                        "__typename": "CheckRun",
                                        "name": "ci",
                                        "status": "COMPLETED",
                                        "conclusion": "SUCCESS",
                                    }
                                ],
                            }
                        },
                    }
                }
            ]
        },
        "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "comments": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "timelineItems": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    }

    def runner(cmd: list[str], *, timeout: int = 30, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(cmd)
        if "name=UpstreamDrift" in joined:
            # 3 PRs exceeds MERGE_SHEPHERD_SCAN_MAX_PRS=2 -> incomplete snapshot must fail closed.
            payload = {
                "data": {
                    "repository": {
                        "mergeQueue": {"entries": {"totalCount": 0}},
                        "armedPullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                        "pullRequests": {
                            "nodes": [
                                eligible_node,
                                {**eligible_node, "number": 102},
                                {**eligible_node, "number": 103},
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                        },
                    }
                }
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
        # All subsequent repos (e.g. Runner_Dashboard, Tools) have 1 PR and must get a fresh budget.
        payload = {
            "data": {
                "repository": {
                    "mergeQueue": {"entries": {"totalCount": 0}},
                    "armedPullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                    "pullRequests": {
                        "nodes": [{**eligible_node, "number": 201}],
                        "pageInfo": {"hasNextPage": False, "endCursor": "c1"},
                    },
                }
            }
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    def fetch_graphql(owner: str, name: str) -> Any:
        return msp._graphql(owner, name, runner=runner, attempts=1, sleep=lambda _: None)

    summary = run_merge_shepherd_pass(
        config=PassConfig(live=False, dry_run=True, repo_root=tmp_path, fetch_attempts=1),
        fetch_graphql=fetch_graphql,
    )
    rows = {row["repo"]: row for row in summary_to_json(summary)["scan_ledger"]}
    assert rows["D-sorganization/UpstreamDrift"]["outcome"] == SCAN_BUDGET_EXHAUSTED
    assert rows["D-sorganization/UpstreamDrift"]["scan_complete"] is False
    assert rows["D-sorganization/Runner_Dashboard"]["outcome"] == SCAN_SCANNED
    assert rows["D-sorganization/Runner_Dashboard"]["scan_complete"] is True
    # Incomplete snapshot for UpstreamDrift must not authorize any arm or disarm for UpstreamDrift.
    assert [a for a in summary.armed if a["repo"] == "D-sorganization/UpstreamDrift"] == []
    assert [d for d in summary.disarmed if d["repo"] == "D-sorganization/UpstreamDrift"] == []
