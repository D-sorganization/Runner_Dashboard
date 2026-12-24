"""RD #5316: three retry-accounting limitations carried over from #5276.

Each test pins one limitation in ``merge_shepherd_requeue``:

1. a visible-green ``CI_TIMEOUT`` removal spends an attempt;
2. the one transient retry needs a PASS recorded after the removal, not a snapshot
   verdict that predates the bounce;
3. one queue attempt is attributed exactly once, even when the removal and its
   ``mergeGroupRuns`` row name the same workflow run.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from coordination import merge_shepherd_requeue as requeue

from tests.unit.test_merge_shepherd_ejection_5012 import HEAD_AT, LATER, _node
from tests.unit.test_merge_shepherd_removal_receipts_5271 import OFFLINE, _check, _removal

#: A removal stamp after ``LATER``, so a PASS there provably saw the bounce.
PASS_AFTER = "2026-11-15T03:00:00Z"
#: A removal stamp before ``LATER``: the PASS judged the pre-bounce tree.
PASS_BEFORE = "2026-11-14T20:00:00Z"
GREEN = (_check("build", "SUCCESS"), _check("docs", "SKIPPED"))
QUALIFIED: dict[str, Any] = {"required_checks_passing": True, "superseding_pass_at": PASS_AFTER}


def _stop(node: dict[str, Any], **over: Any) -> str:
    evidence = requeue.evidence_from_node(node)
    return requeue.suppression_detail(
        head_sha=node["headRefOid"],
        head_committed_at=HEAD_AT,
        removals=evidence["queue_removals"],
        failures=evidence["merge_group_failures"],
        comments=evidence["comment_bodies"],
        **{**QUALIFIED, **over},
    )


def _attempts(node: dict[str, Any]) -> tuple[tuple[str, str, str, str], ...]:
    return requeue.evidence_from_node(node)["merge_group_failures"]


def test_a_visible_green_ci_timeout_still_spends_an_attempt() -> None:
    """A timed-out merge-group run can leave only green check runs behind it."""
    node = _node(7, [_removal(LATER, *GREEN, reason="CI_TIMEOUT")])
    assert _attempts(node) == (("00000007", "unknown", "", LATER),)
    assert _stop(node) == "unknown_merge_group"


def test_green_checks_without_a_timeout_reason_stay_no_attempt() -> None:
    """The control: the reason, not the green evidence, is what spends the attempt."""
    assert _attempts(_node(7, [_removal(LATER, *GREEN)])) == ()
    assert _stop(_node(7, [_removal(LATER, *GREEN)])) == ""


def test_a_pass_recorded_before_the_removal_does_not_qualify_the_retry() -> None:
    node = _node(7, [_removal(LATER, OFFLINE)])
    assert _stop(node, superseding_pass_at=PASS_BEFORE) == "transient_retry_unqualified"


def test_a_pass_at_the_removal_stamp_is_not_after_it() -> None:
    """Equal stamps supersede nothing, so the snapshot still cannot qualify."""
    assert _stop(_node(7, [_removal(LATER, OFFLINE)]), superseding_pass_at=LATER) == "transient_retry_unqualified"


def test_a_pass_after_the_removal_qualifies_the_one_retry() -> None:
    assert _stop(_node(7, [_removal(LATER, OFFLINE)])) == ""


def test_a_transient_run_without_a_removal_stamp_cannot_prove_freshness() -> None:
    node = _node(7, [])
    node["mergeGroupRuns"] = [
        {"headOid": "00000007", "databaseId": 11, "conclusion": "failure", "classification": "transient"}
    ]
    assert _stop(node) == "transient_retry_unqualified"
    # A run's createdAt precedes the removal that ends its queue episode.
    node["mergeGroupRuns"][0]["createdAt"] = PASS_BEFORE
    assert _stop(node) == "transient_retry_unqualified"


def test_one_attempt_is_attributed_once_across_removal_and_run_row() -> None:
    """The same workflow run seen twice is one attempt, not the whole retry budget."""
    removal = _removal(LATER, OFFLINE)
    removal["beforeCommit"]["checkSuites"]["nodes"][0]["workflowRun"]["databaseId"] = 11
    node = _node(7, [removal])
    node["mergeGroupRuns"] = [
        {
            "headOid": "00000007",
            "databaseId": 11,
            "conclusion": "failure",
            "classification": "transient",
            "signature": "tests",
        }
    ]
    assert _attempts(node) == (("00000007", "transient", "tests", LATER),)
    assert _stop(node) == ""


def test_distinct_runs_on_one_head_still_spend_the_retry_cap() -> None:
    first = _removal(LATER, OFFLINE)
    first["beforeCommit"]["checkSuites"]["nodes"][0]["workflowRun"]["databaseId"] = 11
    second = _removal("2026-11-15T02:00:00Z", OFFLINE)
    second["beforeCommit"]["checkSuites"]["nodes"][0]["workflowRun"]["databaseId"] = 12
    assert _stop(_node(7, [first, second])) == "same_head_retry_cap"


def test_concurrent_passes_attribute_the_same_attempt_exactly_once() -> None:
    """Concurrent shepherd passes read one snapshot into the same one-attempt count."""
    removal = _removal(LATER, OFFLINE)
    removal["beforeCommit"]["checkSuites"]["nodes"][0]["workflowRun"]["databaseId"] = 11
    node = _node(7, [removal])
    node["mergeGroupRuns"] = [
        {
            "headOid": "00000007",
            "databaseId": 11,
            "conclusion": "failure",
            "classification": "transient",
            "signature": "tests",
        }
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        observed = list(pool.map(lambda _: _stop(node), range(32)))
        attributed = list(pool.map(lambda _: _attempts(node), range(32)))
    assert set(observed) == {""}
    assert set(attributed) == {(("00000007", "transient", "tests", LATER),)}
