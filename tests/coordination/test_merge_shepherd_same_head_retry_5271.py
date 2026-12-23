"""#5271: one joined receipt per queue removal, and a capped same-head retry.

An unrecognised merge-group failure used to classify as ``transient``, so the
shepherd requeued the same head without limit and kept no record of the removal
it retried against. These tests pin the receipt join and the fail-closed gate.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in ("backend", "scripts"):
    if str(_REPO_ROOT / _sub) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT / _sub))

from coordination.merge_shepherd_requeue import (  # noqa: E402
    evidence_from_node,
    suppression_detail,
)

HEAD = "a" * 40
HEAD_AT = "2026-12-22T10:00:00Z"
PASS_AT = "2026-12-22T09:55:00Z"
MERGE_GROUP_OID = "m" * 40


def _check(name: str, conclusion: str | None = "FAILURE", *, summary: str = "") -> dict[str, Any]:
    return {"name": name, "conclusion": conclusion, "title": "", "summary": summary}


def _removal(
    at: str,
    checks: list[dict[str, Any]] | None = None,
    *,
    reason: str = "CI_FAILURE",
    with_commit: bool = True,
) -> dict[str, Any]:
    event: dict[str, Any] = {"createdAt": at, "reason": reason}
    if with_commit:
        suites = (
            []
            if checks is None
            else [
                {
                    "conclusion": "FAILURE",
                    "workflowRun": {"event": "merge_group", "databaseId": 1},
                    "checkRuns": {"nodes": checks},
                }
            ]
        )
        event["beforeCommit"] = {"oid": MERGE_GROUP_OID, "checkSuites": {"nodes": suites}}
    return event


def _node(events: list[dict[str, Any]], *, merge_group_runs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    node: dict[str, Any] = {
        "headRefOid": HEAD,
        "commits": {"nodes": [{"commit": {"committedDate": HEAD_AT}}]},
        "timelineItems": {"nodes": events},
    }
    if merge_group_runs is not None:
        node["mergeGroupRuns"] = merge_group_runs
    return node


def _suppress(node: dict[str, Any], **kwargs: Any) -> str:
    evidence = evidence_from_node(node)
    return suppression_detail(
        head_sha=HEAD,
        head_committed_at=HEAD_AT,
        removals=evidence["queue_removals"],
        failures=evidence["merge_group_failures"],
        comments=evidence["comment_bodies"],
        **kwargs,
    )


def test_one_joined_receipt_per_queue_removal() -> None:
    node = _node(
        [
            _removal("2026-12-22T09:00:00Z", reason="MANUAL", with_commit=False),
            _removal("2026-12-22T10:05:00Z", [_check("stale generated typescript")]),
            _removal("2026-12-22T10:20:00Z"),
        ]
    )
    evidence = evidence_from_node(node)
    receipts = evidence["removal_receipts"]
    assert [receipt.created_at for receipt in receipts] == [
        "2026-12-22T09:00:00Z",
        "2026-12-22T10:05:00Z",
        "2026-12-22T10:20:00Z",
    ]
    assert [receipt.reason for receipt in receipts] == ["manual", "ci_failure", "ci_failure"]
    # The pre-head removal is recorded, but it can never be this head's attempt.
    # The third removal bounced the head with no merge-group checks, so it is
    # unknown evidence rather than absent (#5271).
    assert [receipt.classification for receipt in receipts] == ["", "deterministic", "unknown"]
    assert receipts[1].merge_group_oid == MERGE_GROUP_OID
    assert receipts[1].signature == "stale generated typescript"
    assert receipts[2].merge_group_oid == MERGE_GROUP_OID
    assert receipts[2].signature == ""
    # The legacy tuples are projections of the same receipts, not a second read.
    assert evidence["queue_removals"] == tuple((receipt.created_at, receipt.reason) for receipt in receipts)


def test_unknown_merge_group_failure_fails_closed() -> None:
    node = _node([_removal("2026-12-22T10:05:00Z", [_check("Fleet Integration Gate")])])
    evidence = evidence_from_node(node)
    assert evidence["merge_group_failures"] == ((HEAD, "unknown", "Fleet Integration Gate"),)
    assert (
        _suppress(
            node,
            required_checks_passing=True,
            superseding_pass_at=PASS_AT,
        )
        == "unknown_merge_group"
    )


def test_unknown_check_outranks_transient_in_one_removal() -> None:
    checks = [
        _check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server"),
        _check("Fleet Integration Gate"),
    ]
    evidence = evidence_from_node(_node([_removal("2026-12-22T10:05:00Z", checks)]))
    assert evidence["merge_group_failures"] == ((HEAD, "unknown", "Fleet Integration Gate"),)


def test_a_merge_group_run_without_a_classification_is_unknown() -> None:
    node = _node(
        [],
        merge_group_runs=[{"headOid": HEAD, "databaseId": 9, "conclusion": "failure"}],
    )
    assert evidence_from_node(node)["merge_group_failures"] == ((HEAD, "", ""),)
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == "unknown_merge_group"


@pytest.mark.parametrize("with_commit", [True, False])
def test_a_removal_without_check_evidence_fails_closed_as_unknown(with_commit: bool) -> None:
    """#5271: an after-head bounce with no merge-group checks is unknown, not no evidence.

    Neither shape may authorize a retry: an empty check-suite connection and a
    removal with no merge-group commit at all both leave the cause unproven.
    """
    node = _node([_removal("2026-12-22T10:05:00Z", with_commit=with_commit)])
    assert evidence_from_node(node)["merge_group_failures"] == ((HEAD, "unknown", ""),)
    assert _suppress(node) == "unknown_merge_group"


@pytest.mark.parametrize("conclusion", [None, "ACTION_REQUIRED", "SKIPPED"])
def test_a_merge_group_check_that_did_not_pass_is_not_proof(conclusion: str | None) -> None:
    """#5271 review: a non-empty check list is not proof that nothing failed.

    An unfinished (``null``), action-required or skipped check never shows a
    pass, so the removal is unknown evidence and must fail closed instead of
    being retried as if no attempt had happened.
    """
    node = _node([_removal("2026-12-22T10:05:00Z", [_check("Fleet Integration Gate", conclusion)])])
    assert evidence_from_node(node)["merge_group_failures"] == ((HEAD, "unknown", ""),)
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == "unknown_merge_group"


def test_a_success_alongside_an_unfinished_check_is_still_unknown() -> None:
    """One green check does not vouch for a sibling that never finished."""
    node = _node(
        [
            _removal(
                "2026-12-22T10:05:00Z",
                [_check("queue entry", "SUCCESS"), _check("Fleet Integration Gate", None)],
            ),
            _removal("2026-12-22T10:40:00Z", [_check("Fleet Integration Gate", None)]),
        ]
    )
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == "unknown_merge_group"


def test_all_green_merge_group_checks_are_not_an_attempt() -> None:
    """Control: a read, all-passing check list keeps the removal armable."""
    checks = [_check("queue entry", "SUCCESS"), _check("optional docs", "SKIPPED")]
    node = _node([_removal("2026-12-22T10:05:00Z", checks)])
    assert evidence_from_node(node)["merge_group_failures"] == ()
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == ""


def test_a_transient_removal_then_an_unclassified_one_fails_closed() -> None:
    """#5271: a later removal with no evidence outranks the earlier transient retry."""
    checks = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    node = _node(
        [
            _removal("2026-12-22T10:05:00Z", checks),
            _removal("2026-12-22T10:20:00Z"),
        ]
    )
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == "unknown_merge_group"


def test_a_queue_cleared_removal_is_not_an_attempt() -> None:
    """A reason that ends the queue episode does not spend the same-head retry."""
    checks = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    node = _node(
        [
            _removal("2026-12-22T10:05:00Z", checks),
            _removal("2026-12-22T10:20:00Z", reason="queue_cleared", with_commit=False),
        ]
    )
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == ""


def test_a_manual_removal_without_check_evidence_keeps_its_own_gate() -> None:
    node = _node([_removal("2026-12-22T10:05:00Z", reason="MANUAL", with_commit=False)])
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == "manual_dequeue"


def test_second_same_head_transient_removal_is_capped() -> None:
    checks = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    node = _node(
        [
            _removal("2026-12-22T10:05:00Z", checks),
            _removal("2026-12-22T10:40:00Z", checks),
        ]
    )
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == "same_head_retry_cap"


@pytest.mark.parametrize(
    ("checks_passing", "pass_at", "labels", "expected"),
    [
        (True, PASS_AT, (), ""),
        (False, PASS_AT, (), "transient_retry_unqualified"),
        (True, "", (), "transient_retry_unqualified"),
        (True, PASS_AT, ("needs-canonical-model",), "transient_retry_unqualified"),
    ],
)
def test_one_same_head_transient_retry_needs_green_checks_a_pass_and_no_hold(
    checks_passing: bool,
    pass_at: str,
    labels: tuple[str, ...],
    expected: str,
) -> None:
    checks = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    node = _node([_removal("2026-12-22T10:05:00Z", checks)])
    assert (
        _suppress(
            node,
            required_checks_passing=checks_passing,
            superseding_pass_at=pass_at,
            labels=labels,
        )
        == expected
    )


def test_an_operator_dequeue_still_names_its_own_reason() -> None:
    checks = [_check("queue entry", "CANCELLED", summary="runner offline; lost communication with the server")]
    node = _node([_removal("2026-12-22T10:05:00Z", checks, reason="MANUAL")])
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == "manual_dequeue"


@pytest.mark.parametrize("conclusion", ["CANCELLED", "TIMED_OUT", "STALE", "STARTUP_FAILURE"])
def test_a_bare_non_success_conclusion_is_not_a_confirmed_transient(conclusion: str) -> None:
    """#5271: the retry rule matches the stored receipt, which calls these unknown."""
    node = _node([_removal("2026-12-22T10:05:00Z", [_check("build", conclusion)])])
    assert _suppress(node, required_checks_passing=True, superseding_pass_at=PASS_AT) == "unknown_merge_group"
