"""#5271: one joined receipt per merge-queue removal, written before any arm."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from coordination import merge_shepherd_requeue as requeue
from coordination.merge_shepherd_pass import PassConfig, PassSummary, run_merge_shepherd_pass, summary_to_json

from scripts import merge_shepherd_pass as script
from tests.unit.test_merge_shepherd_ejection_5012 import HEAD_AT, LATER, REPO, STOP, _node, _plan
from tests.unit.test_merge_shepherd_main import _fresh_run_clock

EARLIER = "2026-11-14T20:00:00Z"
GROUP_SHA = "c" * 40


def _check(name: str, conclusion: str = "FAILURE", summary: str = "") -> dict[str, Any]:
    return {"name": name, "conclusion": conclusion, "title": "", "summary": summary}


def _removal(at: str, *checks: dict[str, Any], reason: str = "failed_checks", more: bool = False) -> dict[str, Any]:
    suite = {
        "id": "suite-1",
        "workflowRun": {"event": "merge_group", "databaseId": 77},
        "checkRuns": {
            "totalCount": len(checks),
            "pageInfo": {"hasNextPage": False},
            "nodes": list(checks),
        },
    }
    return {
        "createdAt": at,
        "reason": reason,
        "actor": {"login": "github-merge-queue"},
        "beforeCommit": {"oid": GROUP_SHA, "checkSuites": {"pageInfo": {"hasNextPage": more}, "nodes": [suite]}},
    }


OFFLINE = _check("tests", summary="The runner lost communication with the server")


def test_receipt_joins_removal_actor_head_and_merge_group_checks() -> None:
    (receipt,) = requeue.removal_receipts(REPO, _node(7, [_removal(LATER, OFFLINE)]))
    assert receipt == {
        "receipt_id": f"{REPO}#7@{LATER}",
        "repo": REPO,
        "pr": 7,
        "removed_at": LATER,
        "reason": "failed_checks",
        "actor": "github-merge-queue",
        "head_sha": "00000007",
        "merge_group_sha": GROUP_SHA,
        "workflow_run_ids": [77],
        "failed_checks": [{"name": "tests", "conclusion": "failure"}],
        "evidence_complete": True,
        "fault": "confirmed_transient",
    }


def test_one_receipt_per_removal_and_older_heads_are_not_misattributed() -> None:
    newest = _removal(LATER, OFFLINE)
    receipts = requeue.removal_receipts(REPO, _node(7, [_removal(EARLIER, OFFLINE), newest, newest]))
    assert [(row["removed_at"], row["head_sha"]) for row in receipts] == [(EARLIER, ""), (LATER, "00000007")]


@pytest.mark.parametrize(
    ("event", "fault"),
    [
        (_removal(LATER, _check("pytest", summary="AssertionError")), "deterministic"),
        (_removal(LATER, OFFLINE, _check("pytest", summary="AssertionError")), "deterministic"),
        (_removal(LATER, _check("pytest", summary="AssertionError: connection reset")), "unknown"),
        (_removal(LATER, OFFLINE, _check("build")), "unknown"),
        (_removal(LATER, _check("build", "TIMED_OUT")), "unknown"),
        (_removal(LATER, _check("build", "CANCELLED")), "unknown"),
        (_removal(LATER, _check("build", "SUCCESS")), "unknown"),
        (_removal(LATER, OFFLINE, more=True), "unknown"),
        (_removal(LATER, OFFLINE, reason="manual"), "operator_dequeue"),
        (_removal(LATER, OFFLINE, reason=""), "unknown"),
        ({"createdAt": LATER, "reason": "failed_checks", "beforeCommit": None}, "unknown"),
    ],
)
def test_only_positive_evidence_confirms_a_transient_fault(event: dict[str, Any], fault: str) -> None:
    (receipt,) = requeue.removal_receipts(REPO, _node(7, [event]))
    assert receipt["fault"] == fault


def test_replayed_removal_keeps_one_receipt_and_only_gains_evidence() -> None:
    partial = requeue.removal_receipts(REPO, _node(7, [_removal(LATER, OFFLINE, more=True)]))
    complete = requeue.removal_receipts(REPO, _node(7, [_removal(LATER, OFFLINE)]))
    assert requeue.merge_removal_receipts(partial, complete) == complete
    assert requeue.merge_removal_receipts(complete, partial) == complete


def test_pass_reports_receipts_even_in_backoff_and_still_blocks_the_retry() -> None:
    node = _node(7, [_removal(LATER, OFFLINE)])
    page = {"pageInfo": {"hasNextPage": False}, "nodes": [node]}
    payload: dict[str, Any] = {
        "repository": {
            "pullRequests": page,
            "armedPullRequests": {"totalCount": 0, "nodes": []},
            "mergeQueue": {"entries": {"totalCount": 99}},
        }
    }
    empty = {"repository": {"pullRequests": {"nodes": []}}}
    summary = run_merge_shepherd_pass(
        config=PassConfig(live=False, dry_run=True, is_drained=lambda _repo, _count: False),
        fetch_graphql=lambda owner, name: payload if f"{owner}/{name}" == REPO else empty,
    )
    assert [row["receipt_id"] for row in summary_to_json(summary)["removal_receipts"]] == [f"{REPO}#7@{LATER}"]
    actions, skips = _plan([node])
    assert actions == []
    assert {"repo": REPO, "pr": 7, "reason": STOP} in skips


def test_receipt_store_is_idempotent_and_never_overwrites_an_unreadable_store(tmp_path: Path) -> None:
    store = tmp_path / "receipts.json"
    receipts = requeue.removal_receipts(REPO, _node(7, [_removal(LATER, OFFLINE)]))
    assert script._record_removal_receipts(store, receipts) is True
    assert script._record_removal_receipts(store, receipts) is True
    assert json.loads(store.read_text(encoding="utf-8")) == receipts
    store.write_text("{broken", encoding="utf-8")
    assert script._record_removal_receipts(store, receipts) is False
    assert store.read_text(encoding="utf-8") == "{broken"


def test_head_stamp_unknown_leaves_the_receipt_unbound() -> None:
    (receipt,) = requeue.removal_receipts(REPO, _node(7, [_removal(LATER, OFFLINE)], head_at=""))
    assert HEAD_AT < LATER
    assert receipt["head_sha"] == ""


def test_live_pass_stores_receipts_before_it_arms(tmp_path: Path, monkeypatch) -> None:
    history = tmp_path / "history.json"
    store = tmp_path / ".merge-shepherd-removal-receipts.json"
    receipts = requeue.removal_receipts(REPO, _node(7, [_removal(LATER, OFFLINE)]))
    summary = PassSummary(
        armed=[{"repo": REPO, "pr": 8, "head_sha": "00000008", "strategy": "merge", "dry_run": False}],
        removal_receipts=receipts,
    )
    seen: list[Any] = []

    def arm(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        seen.append(json.loads(store.read_text(encoding="utf-8")))
        return {"exit_code": 0, "armed": True}

    _fresh_run_clock(monkeypatch)
    monkeypatch.setenv("MERGE_SHEPHERD_LIVE", "true")
    monkeypatch.setenv("INPUT_DRY_RUN", "")
    monkeypatch.setattr(script, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setattr(script, "resolve_merge_shepherd_review_store", lambda **_kwargs: None)
    monkeypatch.setattr(script, "run_merge_shepherd_pass", lambda **_kwargs: summary)
    monkeypatch.setattr(script, "_arm_via_guard", arm)
    script.main(["--repo-root", str(tmp_path), "--scan-history", str(history)])
    assert seen == [receipts]


def test_workflow_caches_the_receipt_store_between_sweeps() -> None:
    workflow = Path(script.__file__).parents[1] / ".github/workflows/merge-shepherd.yml"
    steps = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]["shepherd"]["steps"]
    paths = [str(step["with"]["path"]) for step in steps if str(step.get("uses", "")).startswith("actions/cache/")]
    assert len(paths) == 2
    assert all(".merge-shepherd-removal-receipts.json" in path for path in paths)


# --- The same-head retry rule, decided by the fault the receipt records ------

#: A PASS later than every removal below, because a snapshot verdict recorded before
#: the bounce cannot qualify the retry it never saw (#5316).
PASSED: dict[str, Any] = {"required_checks_passing": True, "superseding_pass_at": "2026-11-15T03:00:00Z"}
AGAIN = "2026-11-15T02:00:00Z"


def _stop(*events: dict[str, Any], **qualified: Any) -> str:
    evidence = requeue.evidence_from_node(_node(7, list(events)))
    return requeue.suppression_detail(
        head_sha="00000007",
        head_committed_at=HEAD_AT,
        removals=evidence["queue_removals"],
        failures=evidence["merge_group_failures"],
        comments=evidence["comment_bodies"],
        **{**PASSED, **qualified},
    )


@pytest.mark.parametrize("conclusion", ["CANCELLED", "TIMED_OUT", "STALE", "STARTUP_FAILURE"])
def test_a_bare_status_is_unknown_and_never_retried(conclusion: str) -> None:
    assert _stop(_removal(LATER, _check("build", conclusion))) == "unknown_merge_group"


@pytest.mark.parametrize(
    "event",
    [
        _removal(LATER, _check("build")),
        _removal(LATER, OFFLINE, _check("build")),
        _removal(LATER, _check("pytest", summary="AssertionError: connection reset")),
        _removal(LATER, _check("build", "SKIPPED")),
        _removal(LATER, _check("build", "ACTION_REQUIRED")),
        _removal(LATER, _check("lint", "SUCCESS"), _check("build", "")),
        {"createdAt": LATER, "reason": "failed_checks", "beforeCommit": None},
    ],
)
def test_an_unproven_bounce_fails_closed(event: dict[str, Any]) -> None:
    assert _stop(event) == "unknown_merge_group"


def test_all_green_merge_group_checks_are_not_an_attempt() -> None:
    assert _stop(_removal(LATER, _check("build", "SUCCESS"), _check("docs", "SKIPPED"))) == ""


@pytest.mark.parametrize(
    ("qualified", "expected"),
    [
        ({}, ""),
        ({"required_checks_passing": False}, "transient_retry_unqualified"),
        ({"superseding_pass_at": ""}, "transient_retry_unqualified"),
        ({"labels": ("needs-canonical-model",)}, "transient_retry_unqualified"),
    ],
)
def test_the_one_transient_retry_must_qualify(qualified: dict[str, Any], expected: str) -> None:
    assert _stop(_removal(LATER, OFFLINE), **qualified) == expected


def test_a_head_gets_one_retry_and_a_replayed_event_spends_none() -> None:
    first = _removal(LATER, OFFLINE)
    assert _stop(first, first) == ""
    assert _stop(first, _removal(AGAIN, OFFLINE)) == "same_head_retry_cap"


def test_queue_episode_and_operator_removals_keep_their_own_gates() -> None:
    cleared = {"createdAt": AGAIN, "reason": "queue_cleared"}
    assert _stop(_removal(LATER, OFFLINE), cleared) == ""
    # A PASS older than the dequeue answers nothing, so the operator hold stands (#4831).
    assert _stop({"createdAt": LATER, "reason": "manual"}, superseding_pass_at=EARLIER) == "manual_dequeue"


def test_an_unclassified_merge_group_run_is_unknown() -> None:
    node = _node(7, [])
    node["mergeGroupRuns"] = [{"headOid": "00000007", "conclusion": "failure"}]
    failures = requeue.evidence_from_node(node)["merge_group_failures"]
    detail = requeue.suppression_detail(
        head_sha="00000007", head_committed_at=HEAD_AT, removals=(), failures=failures, comments=(), **PASSED
    )
    assert detail == "unknown_merge_group"
