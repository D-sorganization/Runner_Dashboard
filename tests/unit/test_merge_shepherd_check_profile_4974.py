"""RD#4974: profile the merge shepherd's UpstreamDrift check retrieval and paging.

The open-PR snapshot is the only part of a repo scan with a cost model
(:data:`OPEN_PR_PAGE_BUDGET`, #4796). The check walk has none: :data:`MAX_CHECK_SUITE_PAGES`
and :data:`MAX_CHECK_RUN_PAGES` authorise requests nothing counts, while ``ScanBudget``
gives each repo 90 s of reads that cost up to ~50 s (#4547). So a proposal to raise a page
or time budget has no measurement behind it.

These tests pin the instrument that supplies one: per repo, how many check requests the
pass made, what each charges in rows (measured from the document with
:func:`graphql_connection_node_count`, never estimated), how long the walk took, and - the
only number that says whether a bigger budget would change a verdict - how many walks
stopped exactly at their page cap.

Live UpstreamDrift shape measured 2026-12-07 through the fleet App: 8 open PRs, 3 with
queue removals, 14 removal events carrying a ``beforeCommit``, 8 check suites and one
33-run merge-group suite per removal commit. Cost scales with removal *events*, not PRs.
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
    CHECK_RETRIEVAL_ROWS,
    CHECK_RUNS_PAGE_QUERY,
    CHECK_SUITES_PAGE_QUERY,
    GRAPHQL_NODE_LIMIT,
    REMOVAL_CHECKS_QUERY,
    CheckRetrievalProfile,
    PassConfig,
    graphql_connection_node_count,
    run_merge_shepherd_pass,
)
from coordination.merge_shepherd_requeue import MAX_CHECK_RUN_PAGES, MAX_CHECK_SUITE_PAGES  # noqa: E402

_QUEUE_OID = "a" * 40
_CREATED_AT = "2026-12-06T10:00:00Z"


def _profile(**requests: int) -> CheckRetrievalProfile:
    """A ledger that made ``requests`` pages of each kind, one bucket per kind."""
    profile = CheckRetrievalProfile()
    for _ in range(requests.get("removal_checks", 0)):
        profile.record("removal_checks")
    for _ in range(requests.get("suite_page", 0)):
        profile.record("suite_page", "oid")
    for _ in range(requests.get("run_page", 0)):
        profile.record("run_page", "suite")
    return profile


# ----------------------------------------------------------------------- the ledger


def test_an_untouched_walk_reports_zero_cost() -> None:
    """A repo with no queue removal must be visibly free, not absent from the report."""
    profile = CheckRetrievalProfile()
    report = profile.as_dict()
    assert profile.requests == 0
    assert profile.rows_charged() == 0
    assert report["requests"] == report["rows"] == report["seconds"] == 0
    assert report["removal_checks"] == report["suite_walks_at_cap"] == report["run_walks_at_cap"] == 0


def test_record_counts_every_request_by_kind() -> None:
    profile = CheckRetrievalProfile()
    profile.record("removal_checks")
    profile.record("removal_checks")
    profile.record("suite_page", "c1")
    for suite in ("s1", "s1", "s2"):
        profile.record("run_page", suite)

    report = profile.as_dict()
    assert (report["removal_checks"], report["suite_pages"], report["run_pages"]) == (2, 1, 3)
    assert (report["requests"], report["suite_walks"], report["run_walks"]) == (6, 1, 2)


@pytest.mark.parametrize("kind", ["", "comments", "snapshot", "REMOVAL_CHECKS"])
def test_record_refuses_a_kind_it_cannot_price(kind: str) -> None:
    """An unpriced kind would silently charge 0 rows, which is the failure to prevent."""
    with pytest.raises(ValueError, match="kind"):
        CheckRetrievalProfile().record(kind, "x")


@pytest.mark.parametrize("kind", ["suite_page", "run_page"])
@pytest.mark.parametrize("key", ["", "   ", None, 7])
def test_paged_walks_require_the_target_they_page(kind: str, key: Any) -> None:
    """Without the suite/commit id, every page lands in one bucket and cap pressure hides."""
    with pytest.raises(ValueError, match="key"):
        CheckRetrievalProfile().record(kind, key)


def test_a_walk_cut_at_a_page_cap_is_flagged_but_a_shorter_one_is_not() -> None:
    """The cap is the knob a budget increase moves; this says whether it actually binds."""
    profile = CheckRetrievalProfile()
    for _ in range(MAX_CHECK_RUN_PAGES):
        profile.record("run_page", "saturated")
    for _ in range(MAX_CHECK_RUN_PAGES - 1):
        profile.record("run_page", "short")
    for _ in range(MAX_CHECK_SUITE_PAGES):
        profile.record("suite_page", "oid-full")
    profile.record("suite_page", "oid-short")

    report = profile.as_dict()
    assert (report["run_pages"], report["suite_pages"]) == (MAX_CHECK_RUN_PAGES * 2 - 1, MAX_CHECK_SUITE_PAGES + 1)
    assert (report["run_walks"], report["suite_walks"]) == (2, 2)
    assert (report["run_walks_at_cap"], report["suite_walks_at_cap"]) == (1, 1)


def test_charged_rows_are_measured_from_the_documents() -> None:
    """The profile prices a request with the same instrument #4796 proved against GitHub."""
    assert CHECK_RETRIEVAL_ROWS == {
        "removal_checks": graphql_connection_node_count(REMOVAL_CHECKS_QUERY),
        "suite_page": graphql_connection_node_count(CHECK_SUITES_PAGE_QUERY),
        "run_page": graphql_connection_node_count(CHECK_RUNS_PAGE_QUERY),
    }
    for kind, rows in CHECK_RETRIEVAL_ROWS.items():
        assert 0 < rows <= GRAPHQL_NODE_LIMIT, f"{kind} charges {rows:,} rows"
    assert _profile(removal_checks=1, suite_page=1, run_page=1).rows_charged() == sum(CHECK_RETRIEVAL_ROWS.values())


def test_seconds_accumulate() -> None:
    profile = CheckRetrievalProfile()
    profile.add_seconds(1.5)
    profile.add_seconds(0.25)
    assert profile.as_dict()["seconds"] == 1.75


@pytest.mark.parametrize("bad", [-0.001, float("nan"), float("inf")])
def test_a_backwards_or_unbounded_span_is_refused(bad: float) -> None:
    with pytest.raises(ValueError, match="seconds"):
        CheckRetrievalProfile().add_seconds(bad)


def test_the_report_is_json_serialisable() -> None:
    """The pass summary reaches the workflow through ``json.dumps`` only."""
    profile = _profile(removal_checks=1, run_page=1)
    profile.add_seconds(0.5)
    assert json.loads(json.dumps(profile.as_dict()))["run_pages"] == 1


# ------------------------------------------------------------------------ the driver


def _mg_suite(suite_id: str) -> dict[str, Any]:
    return {
        "id": suite_id,
        "conclusion": "FAILURE",
        "workflowRun": {"event": "merge_group", "databaseId": 41},
        "checkRuns": {
            "pageInfo": {"hasNextPage": True, "endCursor": "r2"},
            "nodes": [{"name": "unit", "conclusion": "FAILURE", "title": "", "summary": ""}],
        },
    }


def _removal_event(with_checks: bool) -> dict[str, Any]:
    before: dict[str, Any] = {"oid": _QUEUE_OID}
    if with_checks:
        before["checkSuites"] = {
            "pageInfo": {"hasNextPage": True, "endCursor": "s2"},
            "nodes": [_mg_suite("S1")],
        }
    return {"createdAt": _CREATED_AT, "reason": "CI_FAILURE", "beforeCommit": before}


def _open_pr_node(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "autoMergeRequest": None,
        "comments": {"pageInfo": {"hasNextPage": False, "hasPreviousPage": False}, "nodes": []},
        "timelineItems": {"pageInfo": {"hasNextPage": False}, "nodes": [_removal_event(False)]},
    }


def _snapshot_payload(prs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "mergeQueue": {"entries": {"totalCount": 0}},
                "armedPullRequests": {"totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False}},
                "pullRequests": {"nodes": prs, "pageInfo": {"hasNextPage": False, "endCursor": None}},
            }
        }
    }


def _run_page(cursor: str) -> dict[str, Any]:
    return {
        "data": {
            "node": {
                "checkRuns": {
                    "pageInfo": {"hasNextPage": True, "endCursor": f"r{cursor}"},
                    "nodes": [{"name": f"run-{cursor}", "conclusion": "FAILURE", "title": "", "summary": ""}],
                }
            }
        }
    }


def _kind_of(query: str) -> str:
    if "node(id: $id)" in query:
        return "run_page"
    if "object(oid: $oid)" in query:
        return "suite_page"
    if "pullRequest(number: $number)" in query:
        return "removal_checks"
    if "mergeQueue" in query:
        return "snapshot"
    if "pullRequests(states: OPEN" in query:
        return "open_page"
    raise AssertionError(f"unclassified document: {query[:120]}")


class _KindStub:
    """Answer each check-retrieval document by its shape, so request counts are observable."""

    def __init__(self, responses: dict[tuple[str, str | None], Any]) -> None:
        self._responses = responses
        self.seen: list[tuple[str, str | None]] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        query = next(part[len("query=") :] for part in cmd if part.startswith("query="))
        after = next((part[len("after=") :] for part in cmd if part.startswith("after=")), None)
        kind = _kind_of(query)
        self.seen.append((kind, after))
        outcome = self._responses.get((kind, after))
        if outcome is None:
            raise AssertionError(f"unexpected {kind} request after={after!r}; seen {self.seen}")
        if isinstance(outcome, str):
            return subprocess.CompletedProcess(cmd, 1, "", outcome)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(outcome), "")


def _saturated_stub() -> _KindStub:
    """One removal, one suite page, then a run walk that never fits under the cap."""
    terminal = {"data": {"repository": {"object": {"checkSuites": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}}}
    removal = {"data": {"repository": {"pullRequest": {"timelineItems": {"nodes": [_removal_event(True)]}}}}}
    return _KindStub(
        {
            ("snapshot", None): _snapshot_payload([_open_pr_node(140)]),
            ("removal_checks", None): removal,
            ("suite_page", "s2"): terminal,
            **{("run_page", f"r{step}"): _run_page(str(step + 1)) for step in range(2, 7)},
        }
    )


def _clock_at(*values: float):
    steps = list(values)
    return lambda: steps.pop(0) if len(steps) > 1 else steps[0]


def test_graphql_prices_the_check_walk_it_performed() -> None:
    """The driver, not an estimate, reports what the enrichment cost."""
    stub = _saturated_stub()
    profile = CheckRetrievalProfile()
    msp._graphql(
        "D-sorganization",
        "UpstreamDrift",
        runner=stub,
        sleep=lambda _s: None,
        profile=profile,
        clock=_clock_at(100.0, 104.0),
    )

    report = profile.as_dict()
    assert profile.requests == len([k for k, _ in stub.seen if k in CHECK_RETRIEVAL_ROWS]) == 7
    assert (report["removal_checks"], report["suite_pages"], report["run_pages"]) == (1, 1, MAX_CHECK_RUN_PAGES)
    assert (report["run_walks_at_cap"], report["suite_walks_at_cap"]) == (1, 0)
    assert report["seconds"] == 4.0
    assert report["rows"] == (
        CHECK_RETRIEVAL_ROWS["removal_checks"]
        + CHECK_RETRIEVAL_ROWS["suite_page"]
        + MAX_CHECK_RUN_PAGES * CHECK_RETRIEVAL_ROWS["run_page"]
    )


def test_graphql_attaches_the_profile_to_the_payload() -> None:
    """``run_merge_shepherd_pass`` only sees what the payload carries."""
    payload = msp._graphql(
        "D-sorganization", "UpstreamDrift", runner=_saturated_stub(), sleep=lambda _s: None, clock=_clock_at(10.0, 11.5)
    )
    report = payload["check_retrieval"]
    assert (report["requests"], report["seconds"], report["run_walks_at_cap"]) == (7, 1.5, 1)


def test_a_repo_without_removals_costs_no_check_requests() -> None:
    stub = _KindStub({("snapshot", None): _snapshot_payload([{"number": 3, "autoMergeRequest": None}])})
    profile = CheckRetrievalProfile()
    msp._graphql("D-sorganization", "Tools", runner=stub, sleep=lambda _s: None, profile=profile)
    assert [kind for kind, _after in stub.seen] == ["snapshot"]
    assert profile.as_dict()["requests"] == 0


# ----------------------------------------------------------------- into the summary


def test_repo_row_carries_the_reported_profile() -> None:
    from tests.unit.test_merge_shepherd_pass import _EMPTY_REPO_PAYLOAD

    report = _profile(removal_checks=1, run_page=1).as_dict()

    def fetch(_owner: str, name: str) -> dict[str, Any]:
        if name != "UpstreamDrift":
            return dict(_EMPTY_REPO_PAYLOAD)
        return {**_EMPTY_REPO_PAYLOAD, "check_retrieval": report}

    summary = run_merge_shepherd_pass(
        config=PassConfig(live=False, sleep=lambda _s: None, rng=lambda: 1.0), fetch_graphql=fetch
    )
    rows = {row["repo"]: row for row in summary.repos}
    assert rows["D-sorganization/UpstreamDrift"]["check_retrieval"] == report
    assert "check_retrieval" not in rows["D-sorganization/Tools"]


def test_a_missing_profile_is_not_invented_as_zero_cost() -> None:
    """An old or failed fetcher reports nothing; a fabricated 0 would read as measured."""
    from tests.unit.test_merge_shepherd_pass import _EMPTY_REPO_PAYLOAD

    summary = run_merge_shepherd_pass(
        config=PassConfig(live=False, sleep=lambda _s: None, rng=lambda: 1.0),
        fetch_graphql=lambda _owner, _name: dict(_EMPTY_REPO_PAYLOAD),
    )
    assert all("check_retrieval" not in row for row in summary.repos)
