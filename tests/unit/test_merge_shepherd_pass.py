"""Unit tests for merge shepherd pass caps and skip rules."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import yaml

if "fcntl" not in sys.modules and importlib.util.find_spec("fcntl") is None:
    sys.modules["fcntl"] = MagicMock()

import pytest
from coordination.merge_shepherd_exact_head import HeadReviewPass, collect_review_passes_from_store
from coordination.merge_shepherd_pass import (
    SHEPHERD_REPOS,
    PassConfig,
    count_armed_open_pull_requests,
    graphql_nodes,
    holds_gate_failed_payload,
    hub_hold_blocks_pr,
    is_repo_access_error,
    load_skip_list,
    node_to_candidate,
    plan_repo_pass,
    pre_filter_skip_reason,
    resolve_hub_holds_policy,
    resolve_live_arming,
    resolve_merge_shepherd_review_store,
    run_merge_shepherd_pass,
    stitch_armed_pull_request_pages,
    summary_to_json,
)
from staff.store import RunRecord, RunStore


def _review_pass(pr: int, head: str) -> HeadReviewPass:
    return HeadReviewPass(
        pr=pr,
        head_sha=head,
        verdict="approve",
        # #4414: a fixed date aged past the 72 h review-pass window on 2026-11-13 and the
        # planner stopped arming; a pass is "recorded now" whenever the test runs.
        recorded_at=datetime.now(UTC).isoformat(),
    )


def test_resolve_merge_shepherd_review_store_uses_runstore_path_not_repo_checkout(tmp_path, monkeypatch) -> None:
    repo_root = tmp_path / "checkout"
    repo_root.mkdir()
    db_path = tmp_path / "config" / "staff_runs.sqlite3"
    monkeypatch.setenv("STAFF_RUNS_DB", str(db_path))

    store = RunStore(path=db_path)
    store.create_run(
        RunRecord(
            id="review-run-1",
            role="code-reviewer",
            provider="openai",
            model="gpt-test",
            machine="hub",
            repo="Runner_Dashboard",
            target_kind="pr",
            target_ref="42",
            prompt="review",
            status="succeeded",
            outcome="review approve #42 @0000ab010000",
            ended_at="2026-11-10T12:00:00+00:00",
        )
    )

    store.create_run(
        RunRecord(
            id="author-run-1",
            role="implementer",
            provider="claude",
            model="claude-test",
            machine="hub",
            repo="Runner_Dashboard",
            target_kind="issue",
            target_ref="42",
            prompt="implement",
            status="succeeded",
            pr_number=42,
        )
    )
    repo_only = (
        repo_root / "data" / "staff_runs.sqlite3",
        repo_root / "staff_runs.sqlite3",
    )
    assert not any(path.is_file() for path in repo_only)

    resolved = resolve_merge_shepherd_review_store(repo_root=repo_root)
    assert resolved is not None
    passes = collect_review_passes_from_store(resolved, "Runner_Dashboard")
    assert len(passes) == 1
    assert passes[0].pr == 42
    assert passes[0].head_sha == "0000ab010000"


def test_load_skip_list_seeds(tmp_path):
    path = tmp_path / "skip.json"
    path.write_text(
        '{"skip_prs": [{"repo": "D-sorganization/Runner_Dashboard", "number": 2658}]}',
        encoding="utf-8",
    )
    assert load_skip_list(path) == {("D-sorganization/Runner_Dashboard", 2658)}


def test_hub_holds_fail_closed_when_required_but_unreachable():
    def _boom(_url: str, _token: str) -> list:
        raise OSError("timeout")

    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_boom,
        sleep=lambda _seconds: None,
    )
    assert holds == [] and err and err.startswith("holds_unavailable:")


def test_holds_gate_failed_payload_has_no_armed_rows():
    payload = holds_gate_failed_payload(live=True, reason="holds_unavailable:not_configured")
    assert payload["armed"] == []
    assert payload["holds_unavailable"] == "holds_unavailable:not_configured"
    assert payload["status"] == "holds_unavailable"


def test_resolve_live_arming_scheduled_respects_live_var():
    assert (
        resolve_live_arming(
            merge_shepherd_live="true",
            input_dry_run="true",
            cli_dry_run=False,
            github_event_name="schedule",
        )
        is True
    )
    assert (
        resolve_live_arming(
            merge_shepherd_live="true",
            input_dry_run="true",
            cli_dry_run=False,
            github_event_name="workflow_dispatch",
        )
        is False
    )
    assert (
        resolve_live_arming(
            merge_shepherd_live="true",
            input_dry_run="false",
            cli_dry_run=False,
            github_event_name="workflow_dispatch",
        )
        is True
    )


def test_pre_filter_blocks_hold_labels():
    node = {
        "number": 2,
        "mergeStateStatus": "CLEAN",
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        "labels": {"nodes": [{"name": "needs-dieter"}]},
    }
    assert pre_filter_skip_reason(node, repo="D-sorganization/Runner_Dashboard", skip_list=frozenset(), holds=()) == (
        "label_needs_dieter"
    )


def test_pre_filter_changes_requested_and_dirty():
    node = {
        "number": 1,
        "reviewDecision": "CHANGES_REQUESTED",
        "mergeStateStatus": "CLEAN",
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
    }
    assert pre_filter_skip_reason(node, repo="D-sorganization/Runner_Dashboard", skip_list=frozenset(), holds=()) == (
        "changes_requested"
    )
    dirty = dict(node, reviewDecision=None, mergeStateStatus="DIRTY")
    assert pre_filter_skip_reason(dirty, repo="D-sorganization/Runner_Dashboard", skip_list=frozenset(), holds=()) == (
        "merge_state_dirty"
    )


def test_hub_hold_blocks_named_pr():
    holds = [
        {
            "active": True,
            "kind": "schedule",
            "applies_to": ["repo:Runner_Dashboard"],
            "text": "No arm on PR #2658 until deploy hold lifts",
        }
    ]
    assert hub_hold_blocks_pr(repo="D-sorganization/Runner_Dashboard", pr_number=2658, holds=holds) == "hub_hold"
    assert hub_hold_blocks_pr(repo="D-sorganization/Runner_Dashboard", pr_number=999, holds=holds) == ""


def _open_pr_node(number: int, *, review: str = "APPROVED", paths: list[str] | None = None) -> dict:
    file_paths = paths or ["docs/agents/x.md"]
    return {
        "number": number,
        "title": f"pr {number}",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": review,
        "headRefOid": f"sha{number}",
        "additions": 12,
        "deletions": 3,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        "labels": {"nodes": []},
        "files": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"path": p} for p in file_paths],
        },
    }


def test_plan_repo_backoffs_when_queue_deep():
    nodes = [_open_pr_node(10)]
    actions, skips, backoff = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        nodes,
        skip_list=frozenset(),
        holds=(),
        armed_count=4,
        queue_depth=3,
        live=False,
        review_passes=[_review_pass(10, "sha10")],
    )
    assert backoff is True
    assert actions == []


def test_plan_repo_caps_rd_arms_at_two():
    nodes = [_open_pr_node(i) for i in (100, 101, 103)]
    actions, _, backoff = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        nodes,
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=[
            _review_pass(100, "sha100"),
            _review_pass(101, "sha101"),
            _review_pass(103, "sha103"),
        ],
    )
    assert not backoff
    assert len(actions) == 2


def test_plan_repo_zero_arms_for_needs_owner_label() -> None:
    node = _open_pr_node(210, review="APPROVED", paths=["docs/readme.md"])
    node["labels"] = {"nodes": [{"name": "needs-owner"}]}
    actions, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=[_review_pass(210, "sha210")],
    )
    assert actions == []
    assert any(
        s.get("pr") == 210
        and (s.get("reason") == "label_needs_owner" or s.get("reason", "").startswith("no_approval:blocked_label"))
        for s in skips
    )


def test_plan_repo_zero_arms_when_approve_then_changes_requested_on_head() -> None:
    head = "deadbeef" * 5
    node = _open_pr_node(211, review="APPROVED", paths=["docs/readme.md"])
    node["headRefOid"] = head
    node["reviews"] = {
        "nodes": [
            {
                "state": "APPROVED",
                "submittedAt": "2026-11-10T12:00:00Z",
                "author": {"login": "bot-a"},
                "commit": {"oid": head},
            },
            {
                "state": "CHANGES_REQUESTED",
                "submittedAt": "2026-11-10T14:00:00Z",
                "author": {"login": "bot-b"},
                "commit": {"oid": head},
            },
        ]
    }
    actions, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
    )
    assert actions == []
    assert any(s.get("pr") == 211 and "rejected_at_head" in s.get("reason", "") for s in skips)


def test_plan_repo_skips_without_approval_even_for_docs_only():
    approved, docs_only, mixed = (
        _open_pr_node(200, review="APPROVED"),
        _open_pr_node(201, review="REVIEW_REQUIRED", paths=["changes/4245.md"]),
        _open_pr_node(202, review="REVIEW_REQUIRED", paths=["docs/a.md", "backend/x.py"]),
    )
    _, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [approved, docs_only, mixed],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
    )
    reasons = {(s["pr"], s["reason"]) for s in skips}
    assert (202, "no_approval:missing_pass_at_head") in reasons
    assert (201, "no_approval:missing_pass_at_head") in reasons
    actions, _, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [approved],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=[_review_pass(200, "sha200")],
    )
    elig = {a.pr_number: a.eligibility for a in actions}
    assert elig.get(200) == "reviewed"
    assert 201 not in elig


def test_plan_repo_skips_when_head_ref_oid_missing() -> None:
    """Absent head metadata must not plan arming (codex acceptance #4599)."""
    node = _open_pr_node(999, review="REVIEW_REQUIRED", paths=["backend/x.py"])
    node.pop("headRefOid")
    actions, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
    )
    assert actions == []
    assert any(s.get("pr") == 999 and s.get("reason") == "no_approval:missing_pass_at_head" for s in skips)


def test_plan_repo_skips_when_head_ref_oid_empty() -> None:
    node = _open_pr_node(998, review="REVIEW_REQUIRED", paths=["backend/x.py"])
    node["headRefOid"] = ""
    actions, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
    )
    assert actions == []
    assert any(s.get("pr") == 998 and s.get("reason") == "no_approval:missing_pass_at_head" for s in skips)


def test_plan_repo_skips_approved_without_exact_head_pass() -> None:
    node = _open_pr_node(300, review="APPROVED", paths=["backend/server.py"])
    _, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=[],
    )
    assert (300, "no_approval:missing_pass_at_head") in {(s["pr"], s["reason"]) for s in skips}


def test_plan_repo_honours_merge_hold_callback() -> None:
    node = _open_pr_node(400, review="APPROVED", paths=["docs/readme.md"])

    def holds(_repo: str, pr: int) -> str:
        return "reviewer disabled auto-merge" if pr == 400 else ""

    _, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=[_review_pass(400, "sha400")],
        hold_reason=holds,
    )
    assert any(s.get("pr") == 400 and s.get("reason", "").startswith("merge_hold:") for s in skips)


def test_plan_repo_never_arms_when_hub_hold_names_pr():
    holds = [
        {
            "active": True,
            "kind": "schedule",
            "applies_to": ["repo:Runner_Dashboard"],
            "text": "C3 HOLD — block PR #500",
        }
    ]
    node = _open_pr_node(500)
    actions, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=holds,
        armed_count=0,
        queue_depth=0,
        live=True,
    )
    assert actions == []
    assert any(s.get("pr") == 500 and s.get("reason") == "hub_hold" for s in skips)


@pytest.mark.parametrize(
    "mode,url,token,fetch,expect_err",
    [
        ("required", "", "tok", None, "holds_unavailable:not_configured"),
        ("required", "https://hub", "", None, "holds_unavailable:not_configured"),
    ],
)
def test_hub_holds_unavailable_modes(mode, url, token, fetch, expect_err):
    holds, err = resolve_hub_holds_policy(mode=mode, dashboard_url=url, token=token, fetch_holds=fetch)
    assert holds == []
    assert err == expect_err


def test_hub_holds_succeed_with_fleet_token() -> None:
    fetched: list[tuple[str, str]] = []

    def _fetch(url: str, token: str) -> list[dict[str, str]]:
        fetched.append((url, token))
        return [{"active": True, "kind": "schedule", "applies_to": ["*"], "text": "ok"}]

    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="fleet-bearer-secret",
        fetch_holds=_fetch,
    )
    assert err is None
    assert len(holds) == 1
    assert fetched == [("https://hub.example", "fleet-bearer-secret")]


def test_count_armed_open_pull_requests_ignores_unarmed_nodes() -> None:
    nodes = [
        {"number": 1, "autoMergeRequest": {"enabledAt": "2026-11-10T00:00:00Z"}},
        {"number": 2, "autoMergeRequest": None},
        {"number": 3},
    ]
    assert count_armed_open_pull_requests(nodes) == 1


def test_graphql_armed_count_uses_auto_merge_not_open_total() -> None:
    armed_nodes = [{"number": i, "autoMergeRequest": {"enabledAt": "t"} if i <= 2 else None} for i in range(1, 11)]
    payload = {
        "repository": {
            "mergeQueue": {"entries": {"totalCount": 0}},
            "armedPullRequests": {"totalCount": 10, "nodes": armed_nodes},
            "pullRequests": {"nodes": []},
        }
    }
    _, armed_count, _ = graphql_nodes(payload)
    assert armed_count == 2


def test_stitch_armed_pull_request_pages_includes_armed_beyond_first_page() -> None:
    page1 = {
        "nodes": [{"number": i, "autoMergeRequest": None} for i in range(1, 101)],
        "pageInfo": {"hasNextPage": True, "endCursor": "page-1"},
    }
    page2 = {
        "nodes": [{"number": i, "autoMergeRequest": {"enabledAt": "t"}} for i in range(101, 108)],
        "pageInfo": {"hasNextPage": False, "endCursor": "page-2"},
    }
    stitched = stitch_armed_pull_request_pages([page1, page2])
    assert count_armed_open_pull_requests(stitched["nodes"]) == 7

    first_page_only = {
        "repository": {
            "mergeQueue": {"entries": {"totalCount": 0}},
            "armedPullRequests": page1,
            "pullRequests": {"nodes": []},
        }
    }
    _, undercount, _ = graphql_nodes(first_page_only)
    assert undercount == 0

    stitched_payload = {
        "repository": {
            "mergeQueue": {"entries": {"totalCount": 0}},
            "armedPullRequests": stitched,
            "pullRequests": {"nodes": []},
        }
    }
    _, armed_count, _ = graphql_nodes(stitched_payload)
    assert armed_count == 7


def test_plan_repo_backoffs_when_armed_only_on_second_graphql_page() -> None:
    page1 = {
        "nodes": [{"number": i, "autoMergeRequest": None} for i in range(1, 101)],
        "pageInfo": {"hasNextPage": True, "endCursor": "page-1"},
    }
    page2 = {
        "nodes": [{"number": i, "autoMergeRequest": {"enabledAt": "t"}} for i in range(101, 108)],
        "pageInfo": {"hasNextPage": False, "endCursor": "page-2"},
    }
    armed_count = count_armed_open_pull_requests(stitch_armed_pull_request_pages([page1, page2])["nodes"])
    nodes = [_open_pr_node(1)]
    _, _, backoff = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        nodes,
        skip_list=frozenset(),
        holds=(),
        armed_count=armed_count,
        queue_depth=0,
        live=False,
    )
    assert backoff is True


def test_plan_repo_no_backoff_when_many_open_but_only_two_armed() -> None:
    nodes = [_open_pr_node(i, review="APPROVED") for i in range(1, 11)]
    _, _, backoff = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        nodes,
        skip_list=frozenset(),
        holds=(),
        armed_count=2,
        queue_depth=0,
        live=False,
    )
    assert backoff is False


def test_plan_repo_backoffs_when_seven_armed() -> None:
    nodes = [_open_pr_node(1)]
    _, _, backoff = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        nodes,
        skip_list=frozenset(),
        holds=(),
        armed_count=7,
        queue_depth=0,
        live=False,
    )
    assert backoff is True


def test_run_pass_is_dry_when_not_live():
    def fake_graphql(owner: str, name: str):
        return {
            "repository": {
                "mergeQueue": {"entries": {"totalCount": 0}},
                "armedPullRequests": {"totalCount": 0, "nodes": []},
                "pullRequests": {"nodes": []},
            }
        }

    summary = run_merge_shepherd_pass(config=PassConfig(live=False), fetch_graphql=fake_graphql)
    assert len(summary.repos) == len(SHEPHERD_REPOS)
    assert summary.armed == []


# Captured from scheduled run 43363423325 (2026-11-13): gh exits non-zero with one
# denial line per open PR node when the App token cannot read a non-public repo.
_REAL_ACCESS_DENIED = "gh: Resource not accessible by integration" + ("\nResource not accessible by integration" * 11)
_EMPTY_REPO_PAYLOAD = {
    "repository": {
        "mergeQueue": {"entries": {"totalCount": 0}},
        "armedPullRequests": {"totalCount": 0, "nodes": []},
        "pullRequests": {"nodes": []},
    }
}


def _fetch_failing_for(failures: dict[str, str]):
    def fetch(owner: str, name: str):
        message = failures.get(name)
        if message is not None:
            raise OSError(message)
        return _EMPTY_REPO_PAYLOAD

    return fetch


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (_REAL_ACCESS_DENIED, True),
        ("gh: Resource not accessible by integration", True),
        ("gh: Could not resolve to a Repository with the name 'D-sorganization/Tools_Private'.", True),
        ("", False),
        ("graphql failed", False),
        ("gh: HTTP 401: Bad credentials (https://api.github.com/graphql)", False),
        ("gh: API rate limit exceeded for installation ID 1.", False),
        ("gh: Resource not accessible by integration\nSomething went wrong while executing your query.", False),
        ("armed_pull_requests_pagination_incomplete:missing_end_cursor", False),
    ],
)
def test_is_repo_access_error_is_narrow(message: str, expected: bool) -> None:
    assert is_repo_access_error(message) is expected


def test_run_pass_skips_inaccessible_repo_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    fetch = _fetch_failing_for({"Repository_Management": _REAL_ACCESS_DENIED})
    with caplog.at_level("WARNING"):
        summary = run_merge_shepherd_pass(config=PassConfig(live=False), fetch_graphql=fetch)

    assert summary.errors == []
    assert summary.inaccessible_repos == [
        {
            "repo": "D-sorganization/Repository_Management",
            "reason": "Resource not accessible by integration",
        }
    ]
    assert len(summary.repos) == len(SHEPHERD_REPOS) - 1
    assert "D-sorganization/Repository_Management" not in [row["repo"] for row in summary.repos]
    assert "D-sorganization/Repository_Management" in caplog.text
    assert summary_to_json(summary)["inaccessible_repos"] == summary.inaccessible_repos


def test_run_pass_keeps_real_fetch_errors_fatal() -> None:
    fetch = _fetch_failing_for({"UpstreamDrift": "gh: HTTP 502: Bad Gateway"})
    summary = run_merge_shepherd_pass(config=PassConfig(live=False), fetch_graphql=fetch)

    assert summary.errors == ["D-sorganization/UpstreamDrift: gh: HTTP 502: Bad Gateway"]
    assert summary.inaccessible_repos == []


def test_run_pass_fails_when_every_repo_is_inaccessible() -> None:
    def fetch(owner: str, name: str):
        raise OSError(_REAL_ACCESS_DENIED)

    summary = run_merge_shepherd_pass(config=PassConfig(live=False), fetch_graphql=fetch)

    assert summary.repos == []
    assert len(summary.inaccessible_repos) == len(SHEPHERD_REPOS)
    assert summary.errors == [f"all_repos_inaccessible:{len(SHEPHERD_REPOS)}"]


def test_shepherd_repos_contains_all_seven_fleet_repos() -> None:
    assert "D-sorganization/Tools" in SHEPHERD_REPOS
    assert len(SHEPHERD_REPOS) == 7


def _ci_commit(oid: str, at: str, state: str) -> dict:
    return {"commit": {"oid": oid, "committedDate": at, "statusCheckRollup": {"state": state}}}


def test_plan_repo_escalates_two_ci_failed_heads() -> None:
    old, new = "a" * 40, "b" * 40
    node = _open_pr_node(7, review="", paths=["backend/coordination/merge_shepherd.py"])
    node["headRefOid"] = new
    node["reviewDecision"] = ""
    node["commits"] = {
        "nodes": [
            _ci_commit(old, "2026-11-19T10:00:00Z", "FAILURE"),
            _ci_commit(new, "2026-11-19T12:00:00Z", "FAILURE"),
        ]
    }
    actions, skips, backoff = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
    )
    assert backoff is False
    assert actions == []
    row = next(item for item in skips if item.get("pr") == 7)
    assert row["reason"] == "fix_pass_cap"
    assert row["escalation"]["audience"] == "barb"
    assert row["escalation"]["mark"] == "escalate:fix_pass_cap"
    assert new in row["escalation"]["notice"]


def test_plan_repo_single_ci_failure_stays_checks_failed() -> None:
    sha = "c" * 40
    node = _open_pr_node(8, review="", paths=["backend/coordination/merge_shepherd.py"])
    node["headRefOid"] = sha
    node["reviewDecision"] = ""
    node["commits"] = {"nodes": [_ci_commit(sha, "2026-11-19T10:00:00Z", "FAILURE")]}
    actions, skips, _ = plan_repo_pass(
        "D-sorganization/Runner_Dashboard",
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
    )
    assert actions == []
    row = next(item for item in skips if item.get("pr") == 8)
    assert row == {"repo": "D-sorganization/Runner_Dashboard", "pr": 8, "reason": "checks_failed"}


def test_run_pass_records_fix_cap_escalation() -> None:
    old, new = "d" * 40, "e" * 40
    node = _open_pr_node(9, review="", paths=["backend/coordination/merge_shepherd.py"])
    node["headRefOid"] = new
    node["reviewDecision"] = ""
    node["commits"] = {
        "nodes": [
            _ci_commit(old, "2026-11-19T10:00:00Z", "FAILURE"),
            _ci_commit(new, "2026-11-19T12:00:00Z", "ERROR"),
        ]
    }
    payload = {
        "repository": {
            "mergeQueue": {"entries": {"totalCount": 0}},
            "armedPullRequests": {"totalCount": 0, "nodes": []},
            "pullRequests": {"nodes": [node]},
        }
    }

    def fetch(owner: str, name: str):
        if name == "Runner_Dashboard":
            return payload
        return _EMPTY_REPO_PAYLOAD

    summary = run_merge_shepherd_pass(config=PassConfig(live=False), fetch_graphql=fetch)
    assert summary.armed == []
    assert summary.escalations[0]["pr"] == 9
    assert summary.escalations[0]["escalation"]["mark"] == "escalate:fix_pass_cap"
    assert summary_to_json(summary)["escalations"] == summary.escalations


def test_node_to_candidate_reads_head_checks_not_the_oldest_commit() -> None:
    old, new = "f" * 40, "1" * 40
    node = _open_pr_node(11, paths=["backend/x.py"])
    node["headRefOid"] = new
    node["commits"] = {
        "nodes": [
            _ci_commit(old, "2026-11-19T10:00:00Z", "FAILURE"),
            _ci_commit(new, "2026-11-19T12:00:00Z", "SUCCESS"),
        ]
    }
    candidate = node_to_candidate("D-sorganization/Runner_Dashboard", node, is_drained=False, head_sha=new)
    assert candidate.checks_status == "SUCCESS"
    assert candidate.failed_fix_passes == 0


def test_hub_holds_retries_twice_then_returns_holds_without_error(tmp_path) -> None:
    calls = 0
    sleeps: list[float] = []
    expected = [{"active": True, "kind": "schedule", "applies_to": ["*"], "text": "hold"}]
    snap = tmp_path / "holds-snapshot.json"

    def _flaky(_url: str, _token: str) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise OSError(f"blip-{calls}")
        return expected

    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_flaky,
        snapshot_path=snap,
        sleep=sleeps.append,
    )
    assert err is None
    assert holds == expected
    assert calls == 3
    assert sleeps == [2.0, 4.0]
    assert snap.is_file()


def test_hub_holds_three_failures_with_fresh_snapshot_returns_holds_stale_and_no_arms(tmp_path) -> None:
    now = datetime(2026, 12, 21, 6, 0, 0, tzinfo=UTC)
    snap = tmp_path / "holds-snapshot.json"
    saved = [{"active": True, "kind": "schedule", "applies_to": ["*"], "text": "cached"}]
    calls = 0
    sleeps: list[float] = []

    def _ok(_url: str, _token: str) -> list[dict[str, object]]:
        return saved

    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_ok,
        snapshot_path=snap,
        sleep=sleeps.append,
        now=lambda: now,
    )
    assert err is None and holds == saved

    def _boom(_url: str, _token: str) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        raise OSError("network_down")

    later = datetime(2026, 12, 21, 6, 30, 0, tzinfo=UTC)
    stale_holds, stale_err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_boom,
        snapshot_path=snap,
        sleep=sleeps.append,
        now=lambda: later,
    )
    assert calls == 3
    assert stale_holds == saved
    assert stale_err is not None and stale_err.startswith("holds_stale:")
    payload = holds_gate_failed_payload(live=True, reason=stale_err, now=later)
    assert payload["status"] == "holds_stale"
    assert payload["armed"] == []
    assert payload["executed"] == []


def test_hub_holds_three_failures_without_snapshot_fails_closed(tmp_path) -> None:
    calls = 0
    sleeps: list[float] = []
    snap = tmp_path / "missing-holds-snapshot.json"

    def _boom(_url: str, _token: str) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        raise OSError("unreachable")

    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_boom,
        snapshot_path=snap,
        sleep=sleeps.append,
    )
    assert calls == 3
    assert sleeps == [2.0, 4.0]
    assert holds == []
    assert err == "holds_unavailable:unreachable:unreachable"
    payload = holds_gate_failed_payload(live=True, reason=err)
    assert payload["status"] == "holds_unavailable"
    assert payload["armed"] == []


def test_run_merge_shepherd_pass_budget_exhaustion_returns_partial_payload() -> None:
    clock = {"t": 0.0}
    fetched: list[str] = []

    def _fetch(owner: str, name: str):
        fetched.append(f"{owner}/{name}")
        clock["t"] += 8 * 60  # two repos consume 16m > 14m budget
        return _EMPTY_REPO_PAYLOAD

    summary = run_merge_shepherd_pass(
        config=PassConfig(
            live=False,
            wall_clock_deadline=14 * 60,
            monotonic=lambda: clock["t"],
        ),
        fetch_graphql=_fetch,
    )
    assert fetched == list(SHEPHERD_REPOS[:2])
    assert any("pass_budget_exhausted" in e for e in summary.errors)
    payload = summary_to_json(summary)
    assert payload["coverage_status"] == "partial"
    assert payload["status"] == "partial"
    assert payload["partial"] is True
    assert len(payload["repos"]) == 2
    assert len(payload["scan_ledger"]) == len(SHEPHERD_REPOS)


def test_main_run_age_over_threshold_returns_queue_stale_without_arming(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import scripts.merge_shepherd_pass as msp

    monkeypatch.setenv("MERGE_SHEPHERD_LIVE", "true")
    monkeypatch.setenv("MERGE_SHEPHERD_HUB_HOLDS", "required")
    monkeypatch.setenv("RUNNER_DASHBOARD_URL", "https://hub.example")
    monkeypatch.setenv("HUB_FLEET_TOKEN", "tok")
    monkeypatch.setenv("MERGE_SHEPHERD_ENQUEUED_AT", "2026-12-21T05:40:00Z")
    monkeypatch.setattr(msp, "observed_at", lambda: datetime(2026, 12, 21, 6, 0, 0, tzinfo=UTC))

    def _must_not_run(*_a: object, **_k: object) -> object:
        raise AssertionError("stale run must exit before fetching holds or scanning repos")

    monkeypatch.setattr(msp, "_resolve_hub_holds", _must_not_run)
    monkeypatch.setattr(msp, "_arm_via_guard", _must_not_run)
    monkeypatch.setattr(msp, "_disarm_via_guard", _must_not_run)
    monkeypatch.setattr(msp, "_save_scan_history", _must_not_run)
    monkeypatch.setattr(msp, "run_merge_shepherd_pass", _must_not_run)
    rc = msp.main(["--repo-root", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "queue_stale"
    assert payload["armed"] == []
    assert payload["executed"] == []
    assert payload["executed_disarms"] == []
    assert payload["run_age_minutes"] == pytest.approx(20.0)
    assert payload["run_age_source"] == "env"
    assert payload["queue_wait_is_upper_bound"] is True


# ---------------------------------------------------------------------------
# #5205 pre-review corrections: persisted hold snapshots, one shared
# monotonic deadline, and run-age (not queue-wait) staleness.
# ---------------------------------------------------------------------------

_WORKFLOW_PATH = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "merge-shepherd.yml"


def _holds_row(text: str = "cached") -> dict[str, object]:
    return {"active": True, "kind": "schedule", "applies_to": ["*"], "text": text}


def _write_holds_snapshot(path: Path, *, fetched_at: datetime, holds: list[dict[str, object]]) -> None:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "fetched_at": fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "holds": holds,
            }
        ),
        encoding="utf-8",
    )


def _unreachable(_url: str, _token: str) -> list[dict[str, object]]:
    raise OSError("network_down")


def test_merge_shepherd_workflow_persists_holds_snapshot_beside_scan_history() -> None:
    workflow = yaml.safe_load(_WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["shepherd"]["steps"]
    cache_steps = [step for step in steps if str(step.get("uses", "")).startswith("actions/cache/")]
    actions = {str(step["uses"]).split("@", 1)[0] for step in cache_steps}
    assert actions == {"actions/cache/restore", "actions/cache/save"}
    for step in cache_steps:
        path = str(step["with"]["path"])
        assert ".merge-shepherd-scan-history.json" in path
        assert ".merge-shepherd-holds-snapshot.json" in path


@pytest.mark.parametrize(
    ("age_minutes", "snapshot_used"),
    [
        (44.9, True),
        (45.0, False),
        (45.1, False),
        (-5.0, False),
    ],
)
def test_holds_snapshot_age_boundary_and_future_dating(tmp_path: Path, age_minutes: float, snapshot_used: bool) -> None:
    now = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)
    snapshot = tmp_path / "holds.json"
    saved = [_holds_row()]
    _write_holds_snapshot(snapshot, fetched_at=now - timedelta(minutes=age_minutes), holds=saved)
    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_unreachable,
        snapshot_path=snapshot,
        sleep=lambda _seconds: None,
        now=lambda: now,
    )
    assert err is not None
    if snapshot_used:
        assert holds == saved
        assert err.startswith("holds_stale:")
    else:
        assert holds == []
        assert err.startswith("holds_unavailable:unreachable:")


@pytest.mark.parametrize(
    "raw",
    [
        "{not-json",
        '{"version": 1, "fetched_at": "2026-12-21T06:00:00Z"}',
        '{"version": 1, "fetched_at": "not-a-stamp", "holds": []}',
        '{"version": 1, "fetched_at": "2026-12-21T06:00:00Z", "holds": ["row"]}',
        '{"version": 2, "fetched_at": "2026-12-21T06:00:00Z", "holds": []}',
    ],
)
def test_holds_snapshot_corrupt_or_malformed_is_never_used(tmp_path: Path, raw: str) -> None:
    now = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)
    snapshot = tmp_path / "holds.json"
    snapshot.write_text(raw, encoding="utf-8")
    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_unreachable,
        snapshot_path=snapshot,
        sleep=lambda _seconds: None,
        now=lambda: now,
    )
    assert holds == []
    assert err is not None and err.startswith("holds_unavailable:unreachable:")


def test_holds_snapshot_missing_is_never_used(tmp_path: Path) -> None:
    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_unreachable,
        snapshot_path=tmp_path / "absent.json",
        sleep=lambda _seconds: None,
    )
    assert holds == []
    assert err is not None and err.startswith("holds_unavailable:unreachable:")


def test_main_holds_stale_snapshot_is_telemetry_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import scripts.merge_shepherd_pass as msp

    for name in ("MERGE_SHEPHERD_ENQUEUED_AT", "GITHUB_RUN_CREATED_AT", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MERGE_SHEPHERD_LIVE", "true")
    monkeypatch.setattr(msp, "observed_at", lambda: datetime(2026, 12, 21, 6, 0, tzinfo=UTC))
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([_holds_row()], "holds_stale:timeout:10s"))

    def _must_not_run(*_a: object, **_k: object) -> object:
        raise AssertionError("a stale holds snapshot must never arm, disarm or rewrite history")

    for name in ("_arm_via_guard", "_disarm_via_guard", "_save_scan_history", "run_merge_shepherd_pass"):
        monkeypatch.setattr(msp, name, _must_not_run)

    rc = msp.main(["--repo-root", str(tmp_path), "--json"])
    assert rc == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "holds_stale"
    assert payload["armed"] == []
    assert payload["executed"] == []
    assert payload["executed_disarms"] == []


def test_pass_deadlines_share_one_origin_and_keep_stricter_limits() -> None:
    import scripts.merge_shepherd_pass as msp

    deadlines = msp.pass_deadlines(100.0)
    assert deadlines.scan == 100.0 + msp.SCAN_TIMEOUT_SEC
    assert deadlines.action == 100.0 + msp.PASS_TIMEOUT_SEC
    assert deadlines.budget == 100.0 + msp.PASS_WALL_CLOCK_BUDGET_SEC
    assert deadlines.scan < deadlines.action < deadlines.budget


def test_run_merge_shepherd_pass_budget_expires_before_last_repo() -> None:
    clock = {"t": 0.0}
    fetched: list[str] = []

    def _fetch(owner: str, name: str):
        fetched.append(f"{owner}/{name}")
        clock["t"] += 2 * 60
        return _EMPTY_REPO_PAYLOAD

    summary = run_merge_shepherd_pass(
        config=PassConfig(
            live=False,
            wall_clock_deadline=12 * 60,
            monotonic=lambda: clock["t"],
        ),
        fetch_graphql=_fetch,
    )
    assert fetched == list(SHEPHERD_REPOS[:6])
    assert len(summary.scan_ledger) == len(SHEPHERD_REPOS)
    last = summary.scan_ledger[-1]
    assert last["repo"] == SHEPHERD_REPOS[6]
    assert last["outcome"] == "scan_budget_exhausted"
    assert summary.partial is True


def test_hub_holds_retry_wall_time_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    import coordination.merge_shepherd_pass as backend

    clock = {"t": 0.0}
    timeouts: list[float] = []

    def _fake_call(_fetch, _url, _token, timeout_sec):
        timeouts.append(timeout_sec)
        clock["t"] += timeout_sec
        raise OSError("timeout")

    monkeypatch.setattr(backend, "_call_with_timeout", _fake_call)
    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_unreachable,
        sleep=lambda seconds: clock.__setitem__("t", clock["t"] + seconds),
        monotonic=lambda: clock["t"],
        wall_budget_sec=20.0,
    )
    assert holds == []
    assert err is not None and err.startswith("holds_unavailable:unreachable:")
    assert timeouts == [10.0, 8.0]
    assert clock["t"] <= 20.0


def test_call_with_timeout_abandons_a_stuck_worker_without_blocking_exit() -> None:
    import coordination.merge_shepherd_pass as backend

    release = threading.Event()

    def _stuck(_url: str, _token: str) -> list[dict[str, object]]:
        release.wait(5.0)
        return []

    started = time.monotonic()
    try:
        with pytest.raises(OSError, match="timeout"):
            backend._call_with_timeout(_stuck, "https://hub.example", "tok", 0.05)
        elapsed = time.monotonic() - started
        workers = [thread for thread in threading.enumerate() if thread.name.startswith("holds-fetch")]
    finally:
        release.set()
    assert elapsed < 2.0
    assert workers and all(worker.daemon for worker in workers)


def test_run_age_boundaries_future_and_unknown_clocks() -> None:
    from coordination.merge_shepherd_pass import check_run_age_staleness

    now = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)
    stale, age = check_run_age_staleness(enqueued_at=now - timedelta(minutes=10), now=now)
    assert stale is False
    assert age == pytest.approx(10.0)
    stale, age = check_run_age_staleness(enqueued_at=now - timedelta(minutes=10, seconds=1), now=now)
    assert stale is True
    assert age == pytest.approx(10.0 + 1 / 60)
    stale, age = check_run_age_staleness(enqueued_at=now + timedelta(minutes=5), now=now)
    assert (stale, age) == (False, 0.0)
    for unknown in (None, "", "not-a-timestamp"):
        assert check_run_age_staleness(enqueued_at=unknown, now=now) == (False, None)


def test_resolve_run_created_at_retries_then_succeeds() -> None:
    import scripts.merge_shepherd_pass as msp

    calls: list[list[str]] = []

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 1, "", "gh: HTTP 502")
        return subprocess.CompletedProcess(cmd, 0, "2026-12-21T05:40:00Z\n", "")

    stamp = msp.resolve_run_created_at(
        env={
            "GITHUB_REPOSITORY": "D-sorganization/Runner_Dashboard",
            "GITHUB_RUN_ID": "77",
            "MERGE_SHEPHERD_RUN_AGE_GUARD": "1",
        },
        runner=_runner,
        sleep=lambda _seconds: None,
    )
    assert (stamp.stamp, stamp.source, stamp.unknown_reason) == ("2026-12-21T05:40:00Z", "gh_api", "")
    assert len(calls) == 2
    assert calls[0][:3] == ["gh", "api", "repos/D-sorganization/Runner_Dashboard/actions/runs/77"]


def test_resolve_run_created_at_reports_unknown_after_bounded_retries() -> None:
    import scripts.merge_shepherd_pass as msp

    calls: list[list[str]] = []

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        raise OSError("GitHub command timed out")

    stamp = msp.resolve_run_created_at(
        env={
            "GITHUB_REPOSITORY": "D-sorganization/Runner_Dashboard",
            "GITHUB_RUN_ID": "77",
            "MERGE_SHEPHERD_RUN_AGE_GUARD": "1",
        },
        runner=_runner,
        attempts=2,
        sleep=lambda _seconds: None,
    )
    assert stamp.stamp is None
    assert stamp.source == "unknown"
    assert "timed out" in stamp.unknown_reason.lower()
    assert len(calls) == 2


def test_resolve_run_created_at_never_trusts_a_non_github_env_stamp() -> None:
    import scripts.merge_shepherd_pass as msp

    stamp = msp.resolve_run_created_at(
        env={"GITHUB_RUN_CREATED_AT": "2000-01-01T00:00:00Z"},
        runner=lambda _cmd: (_ for _ in ()).throw(AssertionError("no run id means no api call")),
        sleep=lambda _seconds: None,
    )
    assert stamp.stamp is None
    assert stamp.source == "unknown"
    assert stamp.unknown_reason


def test_resolve_run_created_at_does_not_probe_the_api_without_the_guard() -> None:
    import scripts.merge_shepherd_pass as msp

    stamp = msp.resolve_run_created_at(
        env={"GITHUB_REPOSITORY": "D-sorganization/Runner_Dashboard", "GITHUB_RUN_ID": "77"},
        runner=lambda _cmd: (_ for _ in ()).throw(AssertionError("the run-age guard must be opted in")),
        sleep=lambda _seconds: None,
    )
    assert (stamp.stamp, stamp.source, stamp.unknown_reason) == (None, "unknown", "guard_disabled")


def test_resolve_run_created_at_prefers_the_explicit_override() -> None:
    import scripts.merge_shepherd_pass as msp

    stamp = msp.resolve_run_created_at(
        env={
            "MERGE_SHEPHERD_ENQUEUED_AT": "2026-12-21T05:40:00Z",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_RUN_ID": "1",
        },
        runner=lambda _cmd: (_ for _ in ()).throw(AssertionError("override must not hit the API")),
        sleep=lambda _seconds: None,
    )
    assert (stamp.stamp, stamp.source) == ("2026-12-21T05:40:00Z", "env")


def test_main_continues_when_run_age_is_unknown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import scripts.merge_shepherd_pass as msp

    monkeypatch.setattr(msp, "resolve_run_created_at", lambda: msp.RunAgeStamp(None, "unknown", "no_run_id"))
    reached: dict[str, bool] = {}

    def _holds(**_kwargs: object) -> tuple[list[dict[str, object]], str]:
        reached["holds"] = True
        return [], "holds_unavailable:test"

    monkeypatch.setattr(msp, "_resolve_hub_holds", _holds)
    rc = msp.main(["--repo-root", str(tmp_path)])
    assert reached == {"holds": True}
    assert rc == 1
