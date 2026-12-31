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
    guards: list[dict] = []
    _, err = resolve_hub_holds_policy(mode="required", dashboard_url="", token="tok", guards=guards)
    assert err == "holds_unavailable:not_configured"
    payload = holds_gate_failed_payload(live=True, reason=err, guards=guards)
    assert payload["armed"] == []
    assert payload["holds_unavailable"] == "holds_unavailable:not_configured"
    assert payload["status"] == "holds_unavailable"


@pytest.mark.parametrize(
    "guards",
    [
        [{"guard": "holds_read", "status": "timeout", "attempt": 1}],
        [
            {"guard": "holds_read", "status": "holds_unavailable"},
            {"guard": "holds_read", "status": "holds_unavailable"},
        ],
        [{"guard": "holds_read", "status": "snapshot"}],
    ],
    ids=["no-terminal", "two-terminals", "terminal-disagrees-with-reason"],
)
def test_holds_gate_failed_payload_rejects_an_incomplete_receipt(guards):
    with pytest.raises(ValueError, match="holds receipt"):
        holds_gate_failed_payload(live=True, reason="holds_unavailable:unreachable:x", guards=guards)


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


def test_hub_hold_blocks_pr_fails_closed_on_a_malformed_but_dict_row():
    # A dict row with no text would skip every check and read as "no hold applies".
    malformed = {"active": True, "kind": "schedule", "applies_to": ["*"]}
    assert (
        hub_hold_blocks_pr(repo="D-sorganization/Runner_Dashboard", pr_number=999, holds=[malformed])
        == "hub_hold_unreadable:hold_row_text"
    )
    assert (
        hub_hold_blocks_pr(
            repo="D-sorganization/Runner_Dashboard", pr_number=999, holds=[{**malformed, "text": "hold PR #1"}]
        )
        == ""
    )


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        ({"active": True, "kind": "schedule", "text": "absent"}, "hold_row_applies_to_absent"),
        ({"active": True, "kind": "schedule", "applies_to": None, "text": "null"}, "hold_row_applies_to"),
        ({"active": True, "kind": "schedule", "applies_to": [], "text": "empty"}, "hold_row_applies_to"),
    ],
    ids=["absent", "null", "empty"],
)
def test_hold_row_without_a_scope_is_unreadable(row: dict[str, object], problem: str) -> None:
    """Absent is not empty: a scopeless row matches nothing and would read as 'no holds'."""
    from coordination.merge_shepherd_pass import HoldRowSchemaError, hold_row_problem, validate_hold_rows

    assert hold_row_problem(row) == problem
    with pytest.raises(HoldRowSchemaError, match=f"hold_row_schema:{problem}"):
        validate_hold_rows([row])
    assert (
        hub_hold_blocks_pr(repo="D-sorganization/Runner_Dashboard", pr_number=1, holds=[row])
        == f"hub_hold_unreadable:{problem}"
    )


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ("*", ""),
        ("repo:Runner_Dashboard", ""),
        ("barb", ""),
        ("repo:", "hold_row_scope_repo"),
        ("env:prod", "hold_row_scope_unsupported"),
        ("bad scope", "hold_row_scope"),
    ],
    ids=["all", "repo", "role", "repo-empty", "unsupported-prefix", "malformed"],
)
def test_hold_row_scope_must_match_the_hub_vocabulary(entry: str, problem: str) -> None:
    """A scope outside the hub vocabulary matches nothing; refuse it instead of reading it."""
    from coordination.merge_shepherd_pass import HoldRowSchemaError, hold_row_problem, validate_hold_rows

    row = {"active": True, "kind": "schedule", "applies_to": [entry], "text": "hold PR #1"}
    assert hold_row_problem(row) == problem
    if not problem:
        assert len(validate_hold_rows([row])) == 1
        return
    with pytest.raises(HoldRowSchemaError, match=problem):
        validate_hold_rows([row])
    assert (
        hub_hold_blocks_pr(repo="D-sorganization/Runner_Dashboard", pr_number=1, holds=[row])
        == f"hub_hold_unreadable:{problem}"
    )


@pytest.mark.parametrize(
    "kind",
    [["schedule"], {"kind": "schedule"}, 1, None],
    ids=["unhashable-list", "dict", "int", "absent"],
)
def test_hold_row_with_a_non_string_kind_is_a_structured_fault(kind: object) -> None:
    """The type is checked before set membership, so an unhashable kind is a schema reason."""
    from coordination.merge_shepherd_pass import HoldRowSchemaError, hold_row_problem, validate_hold_rows

    row = {"active": True, "kind": kind, "applies_to": ["*"], "text": "hold"}
    assert hold_row_problem(row) == "hold_row_kind"
    with pytest.raises(HoldRowSchemaError, match="hold_row_kind"):
        validate_hold_rows([row])


def _open_pr_node(number: int, *, review: str = "APPROVED", paths: list[str] | None = None) -> dict:
    file_paths = paths or ["docs/agents/x.md"]
    return {
        "number": number,
        "title": f"pr {number}",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": review,
        "headRefOid": f"{number:08x}",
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
        review_passes=[_review_pass(10, "0000000a")],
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
            _review_pass(100, "00000064"),
            _review_pass(101, "00000065"),
            _review_pass(103, "00000067"),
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
        review_passes=[_review_pass(210, "000000d2")],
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
        review_passes=[_review_pass(200, "000000c8")],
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
        review_passes=[_review_pass(400, "00000190")],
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

_EMPTY_REPO_STDOUT = json.dumps({"data": _EMPTY_REPO_PAYLOAD})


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
    stale_guards: list[dict] = []
    stale_holds, stale_err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_boom,
        snapshot_path=snap,
        sleep=sleeps.append,
        now=lambda: later,
        guards=stale_guards,
    )
    assert calls == 3
    assert stale_holds == saved
    assert stale_err is not None and stale_err.startswith("holds_stale:")
    payload = holds_gate_failed_payload(live=True, reason=stale_err, now=later, guards=stale_guards)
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

    guards: list[dict] = []
    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_boom,
        snapshot_path=snap,
        sleep=sleeps.append,
        guards=guards,
    )
    assert calls == 3
    assert sleeps == [2.0, 4.0]
    assert holds == []
    assert err == "holds_unavailable:unreachable:unreachable"
    payload = holds_gate_failed_payload(live=True, reason=err, guards=guards)
    assert payload["status"] == "holds_unavailable"
    assert payload["armed"] == []


def test_holds_snapshot_with_a_malformed_but_dict_row_is_not_a_fallback(tmp_path) -> None:
    now = datetime(2026, 12, 21, 6, 0, 0, tzinfo=UTC)
    snap = tmp_path / "holds-snapshot.json"
    _write_holds_snapshot(snap, fetched_at=now, holds=[{"active": True, "kind": "schedule", "applies_to": ["*"]}])

    def _boom(_url: str, _token: str) -> list[dict[str, object]]:
        raise OSError("unreachable")

    guards: list[dict] = []
    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_boom,
        snapshot_path=snap,
        sleep=lambda _seconds: None,
        now=lambda: now,
        guards=guards,
    )
    # The snapshot exists and is fresh, but one unreadable record makes it unusable:
    # an unreadable record is not a cached hold set.
    assert holds == []
    assert err is not None and err.startswith("holds_unavailable:")
    assert [row["status"] for row in guards if row["guard"] == "holds_read"][-1] == "holds_unavailable"


_CLOCK = {"t": 0.0}


def _real_budget(
    monkeypatch: pytest.MonkeyPatch,
    *,
    deadline: float,
    pass_deadline: float | None = None,
    repo_timeout: int = 5,
):
    """The production adapter, driven by the module's own monotonic clock (#5205)."""
    import scripts.merge_shepherd_pass as msp

    monkeypatch.setattr(msp.time, "monotonic", lambda: _CLOCK["t"])
    monkeypatch.setattr(msp, "REPO_TIMEOUT_SEC", repo_timeout, raising=False)
    return msp.ScanBudget(deadline, pass_deadline=pass_deadline)


def test_pass_budget_and_scan_deadline_are_one_adapter_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last-repo and scan deadlines come from the same adapter, not a second clock.

    ``main`` builds one ``ScanBudget`` from :func:`pass_deadlines` and hands that same
    object to the pass, so tightening only the pass deadline must stop the sweep
    earlier than the scan deadline would. A separate ``wall_clock_deadline`` reading
    its own injected ``monotonic`` would keep reading all four repos.
    """
    import scripts.merge_shepherd_pass as msp

    _CLOCK["t"] = 0.0
    budget = _real_budget(monkeypatch, deadline=120.0, pass_deadline=60.0, repo_timeout=60)
    reads: list[str] = []
    timeouts: list[float] = []

    def _run_command(cmd, *, timeout, **_kwargs):
        timeouts.append(timeout)
        reads.append(next(part.removeprefix("name=") for part in cmd if part.startswith("name=")))
        _CLOCK["t"] += 30.0
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    monkeypatch.setattr(msp, "_run_command", _run_command)

    summary = run_merge_shepherd_pass(
        config=PassConfig(live=False, pass_budget=budget),
        fetch_graphql=budget.fetch,
    )

    # 2 repos x 30 s reaches the 60 s pass deadline; the 120 s scan deadline would
    # have read 4, which is what a double-clock wiring would have done.
    assert reads == [full.split("/", 1)[1] for full in SHEPHERD_REPOS[:2]]
    assert summary.partial is True
    assert summary.status == "partial"
    assert any("pass_budget_exhausted" in error for error in summary.errors)
    assert [row["outcome"] for row in summary.scan_ledger[2:]] == ["scan_budget_exhausted"] * 5
    assert [row["repo"] for row in summary.scan_ledger] == list(SHEPHERD_REPOS)
    assert max(timeouts) <= msp.REQUEST_TIMEOUT_SEC


def test_timed_out_repo_does_not_block_the_next_eligible_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """One repo timing out must leave the shared budget for the next eligible read.

    Driven through :meth:`ScanBudget.fetch` — the real adapter that also sets every
    subprocess timeout — with only the ``gh`` transport (``_run_command``) faked.
    """
    import scripts.merge_shepherd_pass as msp

    _CLOCK["t"] = 0.0
    budget = _real_budget(monkeypatch, deadline=60.0, pass_deadline=600.0)
    started: dict[str, float] = {}

    def _run_command(cmd, *, timeout, **_kwargs):
        name = next(part.removeprefix("name=") for part in cmd if part.startswith("name="))
        started[name] = _CLOCK["t"]
        if name == "UpstreamDrift":
            _CLOCK["t"] += timeout
            raise OSError("GitHub command timed out")
        return subprocess.CompletedProcess(cmd, 0, _EMPTY_REPO_STDOUT, "")

    monkeypatch.setattr(msp, "_run_command", _run_command)

    summary = run_merge_shepherd_pass(
        config=PassConfig(live=False, pass_budget=budget),
        fetch_graphql=budget.fetch,
    )

    rows = {row["repo"]: row for row in summary.scan_ledger}
    cut = next(row for full, row in rows.items() if full.endswith("/UpstreamDrift"))
    assert cut["reason"] == msp.REPO_BUDGET_EXHAUSTED
    assert not any(full.endswith("/UpstreamDrift") for full in summary.completed_scans)
    # The repos after the timed-out one were still read, which is the point.
    assert len(summary.completed_scans) == len(SHEPHERD_REPOS) - 1
    later = [name for name in started if name != "UpstreamDrift"]
    assert later, "a timed-out repo must not consume the budget of the next eligible read"
    # Every later read starts inside the one shared scan deadline (60 s), so the timed-out
    # repo left the rest of the pass usable rather than blocking it.
    assert all(at < 60.0 for name, at in started.items() if name != "UpstreamDrift")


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
    monkeypatch.setenv("MERGE_SHEPHERD_ENQUEUED_AT", "2026-12-21T05:00:00Z")
    monkeypatch.setattr(msp, "observed_at", lambda: datetime(2026, 12, 21, 6, 0, 0, tzinfo=UTC))

    def _must_not_run(*_a: object, **_k: object) -> object:
        raise AssertionError("stale run must exit before fetching holds or scanning repos")

    monkeypatch.setattr(msp, "_resolve_hub_holds", _must_not_run)
    monkeypatch.setattr(msp, "_arm_via_guard", _must_not_run)
    monkeypatch.setattr(msp, "_disarm_via_guard", _must_not_run)
    monkeypatch.setattr(msp, "_save_scan_history", _must_not_run)
    monkeypatch.setattr(msp, "run_merge_shepherd_pass", _must_not_run)
    rc = msp.main(["--repo-root", str(tmp_path), "--json"])
    # A stale queue is not a successful pass: its own exit code, distinct from OK and
    # from the holds gate, so nothing downstream reads "0" as a clean full scan (#5205).
    assert rc == msp.EXIT_QUEUE_STALE == 4
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "queue_stale"
    assert payload["armed"] == []
    assert payload["executed"] == []
    assert payload["executed_disarms"] == []
    assert payload["run_age"]["eligible"] is False
    assert payload["run_age"]["minutes"] == pytest.approx(60.0)
    assert payload["run_age"]["source"] == "env"
    assert payload["run_age"]["queue_wait_is_upper_bound"] is True
    guard = next(record for record in payload["guards"] if record["guard"] == "run_age_clock")
    assert guard["status"] == "queue_stale"
    assert guard["age_minutes"] == pytest.approx(60.0)
    actions = next(record for record in payload["guards"] if record["guard"] == "actions")
    assert actions["status"] == "zero"
    assert actions["armed"] == 0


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


def test_shepherd_rotates_only_scheduled_state_after_restore() -> None:
    workflow = yaml.safe_load(_WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["shepherd"]["steps"]
    restore, save = [step for step in steps if str(step.get("uses", "")).startswith("actions/cache/")]
    assert restore["with"]["key"] == "merge-shepherd-scan-v1-lookup"
    assert restore["with"]["restore-keys"] == "merge-shepherd-scan-v1-"
    assert restore["with"]["path"] == save["with"]["path"]
    assert ".merge-shepherd-removal-receipts.json" in restore["with"]["path"]
    assert workflow["concurrency"]["cancel-in-progress"] is False
    rotate = next(step for step in steps if step.get("id") == "rotate")
    assert steps.index(restore) < steps.index(rotate) < steps.index(save)
    assert "github.event_name == 'schedule'" in rotate["if"]
    assert "!cancelled()" in rotate["if"]
    assert "hashFiles(" in rotate["if"]
    assert rotate["env"]["RESTORED_KEY"] == "${{ steps.restore.outputs.cache-matched-key }}"
    assert restore["id"] == "restore"
    assert "steps.rotate.outcome == 'success'" in save["if"]
    assert "!cancelled()" in save["if"]
    assert save["with"]["key"] == "${{ steps.rotate.outputs.key }}"


def _shepherd_slot(
    slot: str, cache_id: object, created_at: str = "2026-12-28T10:00:00Z", ref: str = "refs/heads/main"
) -> dict[str, object]:
    return {"id": cache_id, "ref": ref, "key": f"merge-shepherd-scan-v1-{slot}", "created_at": created_at}


def _shepherd_inv(*rows: dict[str, object]) -> dict[str, object]:
    return {"total_count": len(rows), "actions_caches": [dict(r) for r in rows]}


def _write_valid_shepherd_state(state_dir: Path) -> Path:
    (state_dir / ".merge-shepherd-scan-history.json").write_text('{"o/r": "2026-12-28T10:00:00Z"}', encoding="utf-8")
    (state_dir / ".merge-shepherd-holds-snapshot.json").write_text(
        '{"version": 1, "fetched_at": "2026-12-28T10:00:00Z", "holds": []}', encoding="utf-8"
    )
    (state_dir / ".merge-shepherd-removal-receipts.json").write_text("[]", encoding="utf-8")
    return state_dir


def _set_shepherd_cache_env(
    monkeypatch: pytest.MonkeyPatch,
    state_dir: Path,
    output: Path,
    *,
    restored: str = "merge-shepherd-scan-v1-slot-b",
    omit: str | None = None,
) -> None:
    for key, value in {
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REPOSITORY": "D-sorganization/Runner_Dashboard",
        "GITHUB_TOKEN": "test-only",
        "RESTORED_KEY": restored,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_WORKSPACE": str(state_dir),
    }.items():
        monkeypatch.delenv(key, raising=False) if key == omit else monkeypatch.setenv(key, value)


def _mock_shepherd_session(slots: list[dict[str, object]]) -> MagicMock:
    session = MagicMock()
    session.get.side_effect = lambda *_a, **_kw: MagicMock(json=MagicMock(return_value=_shepherd_inv(*slots)))
    session.delete.side_effect = lambda url, **_kw: (
        slots.__setitem__(slice(None), [r for r in slots if r["id"] != int(url.rsplit("/", 1)[-1])]) or MagicMock()
    )
    return session


def test_shepherd_cache_rotation_keeps_last_copy_until_next_save(tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    state_dir = _write_valid_shepherd_state(tmp_path)
    prefix = "merge-shepherd-scan-v1-"
    restored = prefix + "1234-1"
    slots: list[dict[str, object]] = []
    session = _mock_shepherd_session(slots)
    for generation in range(10):
        session.delete.reset_mock()
        had_two, oldest_id = len(slots) == 2, (slots[-1]["id"] if len(slots) == 2 else None)
        target = rotate(session, "owner/repo", restored, state_dir=state_dir, sleep=lambda _: None)
        slot_name = "slot-a" if generation % 2 == 0 else "slot-b"
        assert target == prefix + slot_name and target != restored
        if had_two:
            session.delete.assert_called_once_with(
                f"https://api.github.com/repos/owner/repo/actions/caches/{oldest_id}", timeout=15
            )
            assert len(slots) == 1 and slots[0]["key"] == restored
        else:
            session.delete.assert_not_called()
        slots.insert(0, _shepherd_slot(slot_name, generation + 1, f"2026-12-28T10:{generation:02d}:00Z"))
        restored = target
    assert session.get.call_args.kwargs["params"]["ref"] == "refs/heads/main"
    assert session.get.call_args.kwargs["params"]["key"] == prefix + "slot-"


def test_shepherd_rotation_recovers_when_restore_missed_newest_slot_by_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """#5654: a zstd runner cannot see gzip-written slots, so it restores the
    legacy entry. Rotation must not crash and must not delete either slot:
    the newest slot holds history this run never restored, so the run
    publishes a fresh unique key and leaves both slots untouched.
    """
    from scripts.shepherd_cache import _LEGACY_KEY_RE, rotate

    newest = _shepherd_slot("slot-a", 2, "2026-12-28T10:05:00Z")
    older = _shepherd_slot("slot-b", 1, "2026-12-28T10:00:00Z")
    slots = [dict(newest), dict(older)]
    session = _mock_shepherd_session(slots)
    target = rotate(
        session,
        "owner/repo",
        "merge-shepherd-scan-v1-51965381856-1",
        state_dir=_write_valid_shepherd_state(tmp_path),
        sleep=lambda _: None,
    )
    assert _LEGACY_KEY_RE.fullmatch(target)
    assert target not in {newest["key"], older["key"]}
    session.delete.assert_not_called()
    assert [row["id"] for row in slots] == [2, 1]
    warned = capsys.readouterr().err
    assert "::warning::" in warned
    assert "merge-shepherd-scan-v1-51965381856-1" in warned
    assert str(newest["key"]) in warned
    assert target in warned


def test_shepherd_rotation_recovers_legacy_restore_with_single_slot(tmp_path: Path) -> None:
    from scripts.shepherd_cache import _LEGACY_KEY_RE, rotate

    newest = _shepherd_slot("slot-b", 7, "2026-12-28T10:05:00Z")
    slots = [dict(newest)]
    session = _mock_shepherd_session(slots)
    target = rotate(
        session,
        "owner/repo",
        "merge-shepherd-scan-v1-51965381856-1",
        state_dir=_write_valid_shepherd_state(tmp_path),
        sleep=lambda _: None,
    )
    # Even with a free slot, publishing into it would make this run's
    # legacy-derived state the newest slot; the next matched run would then
    # delete the slot holding the unrestored gzip history. Publish unique.
    assert _LEGACY_KEY_RE.fullmatch(target)
    assert target != "merge-shepherd-scan-v1-slot-a"
    session.delete.assert_not_called()
    assert [row["id"] for row in slots] == [7]


def test_shepherd_rotation_recovers_when_restored_slot_is_not_newest(tmp_path: Path) -> None:
    """#5654: restored is the older slot (newest invisible by version).

    The run never restored the newest slot, so it must not delete it.
    Publish a fresh unique key and leave both slots untouched.
    """
    from scripts.shepherd_cache import _LEGACY_KEY_RE, rotate

    newest = _shepherd_slot("slot-a", 2, "2026-12-28T10:05:00Z")
    older = _shepherd_slot("slot-b", 1, "2026-12-28T10:00:00Z")
    slots = [dict(newest), dict(older)]
    session = _mock_shepherd_session(slots)
    target = rotate(
        session,
        "owner/repo",
        str(older["key"]),
        state_dir=_write_valid_shepherd_state(tmp_path),
        sleep=lambda _: None,
    )
    assert _LEGACY_KEY_RE.fullmatch(target)
    assert target not in {newest["key"], older["key"]}
    session.delete.assert_not_called()
    assert [row["id"] for row in slots] == [2, 1]


def test_shepherd_rotation_two_consecutive_zstd_runs_keep_newest_gzip_history(tmp_path: Path) -> None:
    """Reviewer repro on PR 5656: after the gzip->zstd switch, the second
    zstd run must not delete the newest pre-rollout (gzip) slot, whose
    history neither zstd run restored.
    """
    from scripts.shepherd_cache import _LEGACY_KEY_RE, rotate

    slots = [
        _shepherd_slot("slot-b", 2, "2026-12-31T15:00:00Z"),
        _shepherd_slot("slot-a", 1, "2026-12-31T14:00:00Z"),
    ]
    session = _mock_shepherd_session(slots)
    state_dir = _write_valid_shepherd_state(tmp_path)
    legacy = "merge-shepherd-scan-v1-51965381856-1"
    first = rotate(session, "owner/repo", legacy, state_dir=state_dir, sleep=lambda _: None)
    assert _LEGACY_KEY_RE.fullmatch(first)
    # The run-1 save lands under the unique key, invisible to the slot
    # inventory query; run 2 restores it and repeats recovery.
    second = rotate(session, "owner/repo", first, state_dir=state_dir, sleep=lambda _: None)
    assert _LEGACY_KEY_RE.fullmatch(second)
    assert second != first
    session.delete.assert_not_called()
    assert any(row["id"] == 2 for row in slots), "newest pre-rollout history was deleted"
    assert [row["id"] for row in slots] == [2, 1]


def test_shepherd_rotation_skips_save_when_gzip_runner_misses_zstd_only_slots(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A gzip-only runner facing zstd-only slots restores nothing; rotation
    must not publish a unique key (it would permanently shadow the good
    slots) and must not delete any slot. Returning an empty key makes the
    save step skip, preserving the slots for a matching runner."""
    from scripts.shepherd_cache import rotate

    newest = _shepherd_slot("slot-a", 2, "2026-12-28T10:05:00Z")
    older = _shepherd_slot("slot-b", 1, "2026-12-28T10:00:00Z")
    slots = [dict(newest), dict(older)]
    session = _mock_shepherd_session(slots)
    target = rotate(
        session,
        "owner/repo",
        "",
        state_dir=_write_valid_shepherd_state(tmp_path),
        sleep=lambda _: None,
    )
    assert target == ""
    session.delete.assert_not_called()
    assert [row["id"] for row in slots] == [2, 1]
    warned = capsys.readouterr().err
    assert "::warning::" in warned and str(newest["key"]) in warned and "publishing=none" in warned


def test_shepherd_rotation_miss_once_then_normal_restore_saves_to_slot(tmp_path: Path) -> None:
    """Reviewer repro on PR 5656: actions/cache reports a failed restore as
    a miss (restored=""). Publishing a unique key for that near-empty state
    would make it the newest restored entry on the next run, shadowing the
    good slots forever. Instead the miss publishes nothing, so the next
    healthy run restores the newest slot and saves to the other slot."""
    from scripts.shepherd_cache import _SLOTS, rotate

    newest = _shepherd_slot("slot-a", 2, "2026-12-28T10:05:00Z")
    older = _shepherd_slot("slot-b", 1, "2026-12-28T10:00:00Z")
    slots = [dict(newest), dict(older)]
    session = _mock_shepherd_session(slots)
    state_dir = _write_valid_shepherd_state(tmp_path)
    miss_key = rotate(session, "owner/repo", "", state_dir=state_dir, sleep=lambda _: None)
    assert miss_key == ""
    session.delete.assert_not_called()
    assert [row["id"] for row in slots] == [2, 1]
    # No unique entry was published, so the next run restores the newest
    # slot normally and its save targets the other slot.
    next_key = rotate(session, "owner/repo", str(newest["key"]), state_dir=state_dir, sleep=lambda _: None)
    assert next_key in _SLOTS
    assert next_key == str(older["key"])
    assert [row["id"] for row in slots] == [2]


def test_shepherd_rotation_alternating_runner_classes_never_delete_unrestored_newest(tmp_path: Path) -> None:
    """Alternating zstd/gzip runs: a mismatched run deletes nothing; only a
    run that restored the newest slot may recycle its older ancestor."""
    from scripts.shepherd_cache import rotate

    slots = [
        _shepherd_slot("slot-b", 2, "2026-12-31T15:00:00Z"),
        _shepherd_slot("slot-a", 1, "2026-12-31T14:00:00Z"),
    ]
    session = _mock_shepherd_session(slots)
    state_dir = _write_valid_shepherd_state(tmp_path)
    # zstd run: restores legacy only.
    zstd_key = rotate(
        session, "owner/repo", "merge-shepherd-scan-v1-51965381856-1", state_dir=state_dir, sleep=lambda _: None
    )
    session.delete.assert_not_called()
    # gzip run: restores the newest slot; may recycle only its ancestor.
    gzip_target = rotate(
        session, "owner/repo", "merge-shepherd-scan-v1-slot-b", state_dir=state_dir, sleep=lambda _: None
    )
    assert gzip_target == "merge-shepherd-scan-v1-slot-a"
    assert [row["id"] for row in slots] == [2]
    slots.insert(0, _shepherd_slot("slot-a", 3, "2026-12-31T16:00:00Z"))
    session.delete.reset_mock()
    # zstd run again: restores its unique-key entry, not the newest slot.
    rotate(session, "owner/repo", zstd_key, state_dir=state_dir, sleep=lambda _: None)
    session.delete.assert_not_called()
    assert [row["id"] for row in slots] == [3, 2], "alternating classes deleted each other's newest generation"


@pytest.mark.parametrize("restored", ["merge-shepherd-scan-v1-garbage", "slot-a", "../slot-a"])
def test_shepherd_rotation_still_refuses_unrecognized_restored_key(restored: str, tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    session = MagicMock()
    session.get.return_value.json.return_value = _shepherd_inv(
        _shepherd_slot("slot-a", 2, "2026-12-28T10:05:00Z"),
        _shepherd_slot("slot-b", 1, "2026-12-28T10:00:00Z"),
    )
    with pytest.raises(ValueError, match="not restored"):
        rotate(session, "owner/repo", restored, state_dir=_write_valid_shepherd_state(tmp_path), sleep=lambda _: None)
    session.delete.assert_not_called()


@pytest.mark.parametrize("bad_restored", [True, 123, None, b"merge-shepherd-scan-v1-slot-a"])
def test_shepherd_rotation_rejects_non_string_restored_key_before_io(bad_restored: object, tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    session = MagicMock()
    with pytest.raises(ValueError, match="restored"):
        rotate(
            session,
            "owner/repo",
            bad_restored,  # type: ignore[arg-type]
            state_dir=_write_valid_shepherd_state(tmp_path),
            sleep=lambda _: None,
        )
    session.get.assert_not_called()
    session.delete.assert_not_called()


def test_merge_shepherd_workflow_ensures_zstd_after_cache_restore() -> None:
    """#5654: zstd must be installed after restore and before save.

    Installing before restore would make a gzip runner miss the newest
    gzip slot; installing between restore and save lets that runner carry
    the newest gzip state forward into its zstd save. The install is gated
    exactly like the rotate step, so a workflow_dispatch run or a run whose
    restored state is absent never installs zstd before its history was
    carried forward by a successful rotate/save.
    """
    workflow = yaml.safe_load(_WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["shepherd"]["steps"]
    restore_idx = next(
        i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/cache/restore")
    )
    save_idx = next(i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/cache/save"))
    zstd_steps = [step for step in steps[restore_idx + 1 : save_idx] if "zstd" in str(step.get("run", ""))]
    assert zstd_steps
    rotate_step = next(step for step in steps if step.get("id") == "rotate")
    assert zstd_steps[0].get("if") == rotate_step.get("if")


@pytest.mark.parametrize("problem", ["foreign", "duplicate", "truncated", "invalid-id"])
def test_shepherd_rotation_refuses_ambiguous_cache_state(problem: str, tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    session = MagicMock()
    newest = _shepherd_slot("slot-a", 2, "2026-12-28T10:05:00Z")
    older = _shepherd_slot("slot-b", 1, "2026-12-28T10:00:00Z")
    restored = str(newest["key"])
    if problem == "foreign":
        older["ref"] = "refs/heads/feature"
    if problem == "duplicate":
        older["key"] = newest["key"]
    if problem == "invalid-id":
        older["id"] = 2
    session.get.return_value.json.return_value = {
        "total_count": 3 if problem == "truncated" else 2,
        "actions_caches": [newest, older],
    }
    with pytest.raises(ValueError):
        rotate(session, "owner/repo", restored, state_dir=_write_valid_shepherd_state(tmp_path), sleep=lambda _: None)
    session.delete.assert_not_called()


def test_shepherd_rotation_never_publishes_a_key_on_failed_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import shepherd_cache

    output = tmp_path / "outputs"
    _set_shepherd_cache_env(monkeypatch, _write_valid_shepherd_state(tmp_path), output)
    slots = [_shepherd_slot("slot-b", 2, "2026-12-28T10:05:00Z"), _shepherd_slot("slot-a", 1, "2026-12-28T10:00:00Z")]
    session = _mock_shepherd_session(slots)
    saved_delete = session.delete.side_effect
    session.delete.side_effect = None
    session.delete.return_value.raise_for_status.side_effect = shepherd_cache.requests.HTTPError
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session
    monkeypatch.setattr(shepherd_cache.requests, "Session", factory)
    with pytest.raises(shepherd_cache.requests.HTTPError):
        shepherd_cache.main()
    assert not output.exists()

    session.delete.return_value.raise_for_status.side_effect = None
    session.delete.side_effect = saved_delete
    shepherd_cache.main()
    assert output.read_text(encoding="utf-8") == "key=merge-shepherd-scan-v1-slot-a\n"


def test_shepherd_rotation_polls_until_deleted_slot_disappears(tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    current, older = (
        _shepherd_slot("slot-b", 202, "2026-12-28T12:00:00Z"),
        _shepherd_slot("slot-a", 201, "2026-12-28T11:00:00Z"),
    )
    responses = iter([_shepherd_inv(current, older), _shepherd_inv(current, older), _shepherd_inv(current)])
    session = MagicMock()
    session.get.side_effect = lambda *_a, **_kw: MagicMock(json=MagicMock(return_value=next(responses)))
    sleeps: list[float] = []
    target = rotate(
        session,
        "D-sorganization/Runner_Dashboard",
        "merge-shepherd-scan-v1-slot-b",
        state_dir=_write_valid_shepherd_state(tmp_path),
        delete_poll_attempts=4,
        delete_poll_interval_s=0.25,
        sleep=sleeps.append,
    )
    assert target == "merge-shepherd-scan-v1-slot-a" and session.get.call_count == 3 and sleeps == [0.25]
    session.delete.assert_called_once_with(
        "https://api.github.com/repos/D-sorganization/Runner_Dashboard/actions/caches/201", timeout=15
    )


def test_shepherd_rotation_fails_closed_when_deleted_slot_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import shepherd_cache

    output = tmp_path / "outputs"
    _set_shepherd_cache_env(monkeypatch, _write_valid_shepherd_state(tmp_path), output)
    factory = MagicMock()
    monkeypatch.setattr(shepherd_cache.requests, "Session", factory)
    monkeypatch.setattr(shepherd_cache.time, "sleep", lambda _: None)
    factory.return_value.__enter__.return_value.get.return_value.json.return_value = _shepherd_inv(
        _shepherd_slot("slot-b", 202, "2026-12-28T12:00:00Z"), _shepherd_slot("slot-a", 201, "2026-12-28T11:00:00Z")
    )
    with pytest.raises(TimeoutError, match="still present"):
        shepherd_cache.main()
    assert not output.exists()


@pytest.mark.parametrize(
    "files",
    [
        {},
        {".merge-shepherd-scan-history.json": ""},
        {".merge-shepherd-holds-snapshot.json": "   \n"},
        {".merge-shepherd-scan-history.json": '{"repo":'},
        {".merge-shepherd-scan-history.json": "[]"},
        {".merge-shepherd-holds-snapshot.json": "[]"},
        {".merge-shepherd-removal-receipts.json": "{}"},
        {
            ".merge-shepherd-scan-history.json": '{"o/r": "2026-12-28T10:00:00Z"}',
            ".merge-shepherd-holds-snapshot.json": "",
        },
    ],
)
def test_shepherd_rotation_does_not_delete_older_slot_on_invalid_state(files: dict[str, str], tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    session = MagicMock()
    with pytest.raises(ValueError, match="state|json|empty"):
        rotate(session, "owner/repo", "merge-shepherd-scan-v1-slot-b", state_dir=tmp_path, sleep=lambda _: None)
    session.delete.assert_not_called()
    session.get.assert_not_called()


@pytest.mark.parametrize(
    "bad_repo",
    ["", "noslash", "D-sorganization/../evil", "D-sorganization/..", "./Runner_Dashboard", "o/r?x=1", "o/r b"],
)
def test_shepherd_rotation_rejects_invalid_repository_slug(bad_repo: str, tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    session = MagicMock()
    with pytest.raises(ValueError, match="repository"):
        rotate(session, bad_repo, "", state_dir=_write_valid_shepherd_state(tmp_path), sleep=lambda _: None)
    session.get.assert_not_called()
    session.delete.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "not-a-dict",
        {},
        {"actions_caches": []},
        {"total_count": 0},
        {"total_count": 1, "actions_caches": {}},
        {"total_count": False, "actions_caches": []},
        {"total_count": True, "actions_caches": [_shepherd_slot("slot-a", 1)]},
        {"total_count": 1, "actions_caches": ["bad-row"]},
        {"total_count": 1, "actions_caches": [{}]},
        {"total_count": 1, "actions_caches": [_shepherd_slot("slot-a", True)]},
        {"total_count": 1, "actions_caches": [_shepherd_slot("slot-a", 10, "2026-12-28T10:00:00")]},
    ],
)
def test_shepherd_rotation_raises_value_error_on_malformed_inventory(payload: object, tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    session = MagicMock()
    session.get.return_value.json.return_value = payload
    with pytest.raises(ValueError):
        rotate(session, "owner/repo", "merge-shepherd-scan-v1-slot-a", state_dir=_write_valid_shepherd_state(tmp_path))
    session.delete.assert_not_called()


@pytest.mark.parametrize(
    ("ts_a", "ts_b"),
    [("2026-12-28T10:00:00Z", "2026-12-28T10:00:00Z"), ("2026-12-28T10:00:00Z", "2026-12-28T10:00:00+00:00")],
)
def test_shepherd_rotation_refuses_to_delete_when_created_at_ties(ts_a: str, ts_b: str, tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    session = MagicMock()
    session.get.return_value.json.return_value = _shepherd_inv(
        _shepherd_slot("slot-b", 102, ts_a), _shepherd_slot("slot-a", 101, ts_b)
    )
    with pytest.raises(ValueError, match="order|timestamp|tie"):
        rotate(session, "owner/repo", "merge-shepherd-scan-v1-slot-b", state_dir=_write_valid_shepherd_state(tmp_path))
    session.delete.assert_not_called()


def test_shepherd_rotation_orders_distinct_timestamps_deterministically(tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    older = _shepherd_slot("slot-a", 101, "2026-12-28T10:00:00Z")
    newer = _shepherd_slot("slot-b", 102, "2026-12-28T11:00:00Z")
    responses = iter([_shepherd_inv(older, newer), _shepherd_inv(newer)])
    session = MagicMock()
    session.get.side_effect = lambda *_a, **_kw: MagicMock(json=MagicMock(return_value=next(responses)))
    target = rotate(
        session, "owner/repo", "merge-shepherd-scan-v1-slot-b", state_dir=_write_valid_shepherd_state(tmp_path)
    )
    assert target == "merge-shepherd-scan-v1-slot-a"
    session.delete.assert_called_once_with("https://api.github.com/repos/owner/repo/actions/caches/101", timeout=15)


@pytest.mark.parametrize(
    "missing_var",
    ["GITHUB_EVENT_NAME", "GITHUB_REF", "GITHUB_TOKEN", "GITHUB_REPOSITORY", "RESTORED_KEY", "GITHUB_OUTPUT"],
)
def test_shepherd_cache_main_raises_value_error_on_missing_env(
    missing_var: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import shepherd_cache

    output = tmp_path / "outputs"
    _set_shepherd_cache_env(monkeypatch, _write_valid_shepherd_state(tmp_path), output, restored="", omit=missing_var)
    with pytest.raises(ValueError, match=missing_var):
        shepherd_cache.main()
    assert not output.exists()


def test_shepherd_rotation_fails_closed_if_surviving_slot_vanishes_during_poll(tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    current = _shepherd_slot("slot-b", 202, "2026-12-28T12:00:00Z")
    older = _shepherd_slot("slot-a", 201, "2026-12-28T11:00:00Z")
    responses = iter([_shepherd_inv(current, older), _shepherd_inv()])
    session = MagicMock()
    session.get.side_effect = lambda *_a, **_kw: MagicMock(json=MagicMock(return_value=next(responses)))
    with pytest.raises(ValueError, match="disappeared"):
        rotate(session, "owner/repo", "merge-shepherd-scan-v1-slot-b", state_dir=_write_valid_shepherd_state(tmp_path))


def test_shepherd_cache_main_allows_empty_restored_key_on_cold_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import shepherd_cache

    output = tmp_path / "outputs"
    _set_shepherd_cache_env(monkeypatch, _write_valid_shepherd_state(tmp_path), output, restored="")
    factory = MagicMock()
    factory.return_value.__enter__.return_value.get.return_value.json.return_value = _shepherd_inv()
    monkeypatch.setattr(shepherd_cache.requests, "Session", factory)
    shepherd_cache.main()
    assert output.read_text(encoding="utf-8") == "key=merge-shepherd-scan-v1-slot-a\n"


def _shepherd_resp(status: int, payload: object = None, headers: dict[str, str] | None = None) -> MagicMock:
    import requests

    resp = MagicMock(status_code=status, headers=dict(headers or {}))
    resp.json.return_value = payload
    resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}", response=resp) if status >= 400 else None
    return resp


def _two_shepherd_slots() -> tuple[dict[str, object], dict[str, object]]:
    return (
        _shepherd_slot("slot-b", 202, "2026-12-28T12:00:00Z"),
        _shepherd_slot("slot-a", 201, "2026-12-28T11:00:00Z"),
    )


def test_shepherd_cache_retries_transient_429_and_5xx_with_bounded_backoff(tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    current, older = _two_shepherd_slots()
    get_resps = iter(
        [
            _shepherd_resp(429, headers={"Retry-After": "999"}),
            _shepherd_resp(503),
            _shepherd_resp(200, _shepherd_inv(current, older)),
            _shepherd_resp(502),
            _shepherd_resp(200, _shepherd_inv(current)),
        ]
    )
    del_resps = iter([_shepherd_resp(500), _shepherd_resp(204)])
    session = MagicMock()
    session.get.side_effect = lambda *_a, **_kw: next(get_resps)
    session.delete.side_effect = lambda *_a, **_kw: next(del_resps)
    sleeps: list[float] = []
    target = rotate(
        session, "owner/repo", str(current["key"]), state_dir=_write_valid_shepherd_state(tmp_path), sleep=sleeps.append
    )
    assert target == older["key"] and session.get.call_count == 5 and session.delete.call_count == 2
    assert len(sleeps) == 4 and all(0.0 < s <= 8.0 for s in sleeps)


@pytest.mark.parametrize(
    ("status_code", "op", "expected_calls"),
    [
        (429, "get", 3),
        (500, "get", 3),
        (503, "get", 3),
        (429, "delete", 3),
        (500, "delete", 3),
        (503, "delete", 3),
        (401, "get", 1),
        (403, "get", 1),
        (422, "get", 1),
        (404, "get", 1),
        (401, "delete", 1),
        (403, "delete", 1),
        (422, "delete", 1),
    ],
)
def test_shepherd_cache_http_error_retry_and_fail_closed_matrix(
    status_code: int, op: str, expected_calls: int, tmp_path: Path
) -> None:
    import requests

    from scripts.shepherd_cache import rotate

    current, older = _two_shepherd_slots()
    session = MagicMock()
    if op == "get":
        session.get.side_effect = lambda *_a, **_kw: _shepherd_resp(status_code)
    else:
        session.get.return_value = _shepherd_resp(200, _shepherd_inv(current, older))
        session.delete.side_effect = lambda *_a, **_kw: _shepherd_resp(status_code)
    sleeps: list[float] = []
    with pytest.raises(requests.HTTPError):
        rotate(
            session,
            "owner/repo",
            str(current["key"]),
            state_dir=_write_valid_shepherd_state(tmp_path),
            sleep=sleeps.append,
        )
    assert len(sleeps) == expected_calls - 1
    assert (session.get.call_count if op == "get" else session.delete.call_count) == expected_calls
    if op == "get":
        session.delete.assert_not_called()


@pytest.mark.parametrize("post_delete", ["consistent", "still-present", "surviving-gone"])
def test_shepherd_cache_delete_404_tolerated_only_when_inventory_consistent(post_delete: str, tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    current, older = _two_shepherd_slots()
    follow_up = {
        "consistent": _shepherd_inv(current),
        "still-present": _shepherd_inv(current, older),
        "surviving-gone": _shepherd_inv(),
    }[post_delete]
    responses = iter(
        [
            _shepherd_resp(200, _shepherd_inv(current, older)),
            _shepherd_resp(200, follow_up),
            _shepherd_resp(200, follow_up),
        ]
    )
    session = MagicMock()
    session.get.side_effect = lambda *_a, **_kw: next(responses)
    session.delete.return_value = _shepherd_resp(404)
    kwargs = dict(state_dir=_write_valid_shepherd_state(tmp_path), delete_poll_attempts=2, sleep=lambda _: None)
    if post_delete == "consistent":
        assert rotate(session, "owner/repo", str(current["key"]), **kwargs) == older["key"]
        assert session.get.call_count == 2 and session.delete.call_count == 1
    else:
        exc_type, pattern = (
            (TimeoutError, "still present") if post_delete == "still-present" else (ValueError, "disappeared")
        )
        with pytest.raises(exc_type, match=pattern):
            rotate(session, "owner/repo", str(current["key"]), **kwargs)


@pytest.mark.parametrize("bad_interval", [float("nan"), float("inf"), float("-inf"), -0.1, True, "1.0"])
def test_shepherd_cache_rejects_non_finite_delete_poll_interval_before_io(bad_interval: object, tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    session = MagicMock()
    with pytest.raises(ValueError, match="delete_poll_interval_s"):
        rotate(
            session,
            "owner/repo",
            "merge-shepherd-scan-v1-slot-b",
            state_dir=tmp_path / "missing",
            delete_poll_interval_s=bad_interval,  # type: ignore[arg-type]
        )
    session.get.assert_not_called()
    session.delete.assert_not_called()


def test_shepherd_cache_inventory_enforces_explicit_pagination_and_total_count(tmp_path: Path) -> None:
    from scripts.shepherd_cache import rotate

    state_dir = _write_valid_shepherd_state(tmp_path)
    slot_a = _shepherd_slot("slot-a", 101, "2026-12-28T10:00:00Z")
    session = MagicMock()
    session.get.return_value = _shepherd_resp(200, _shepherd_inv(slot_a))
    assert rotate(session, "owner/repo", str(slot_a["key"]), state_dir=state_dir) == "merge-shepherd-scan-v1-slot-b"
    params = session.get.call_args.kwargs["params"]
    assert type(params.get("per_page")) is int and params["per_page"] >= 2 and params.get("page") == 1

    for resp, pattern in (
        (
            _shepherd_resp(
                200,
                _shepherd_inv(slot_a),
                headers={"Link": '<https://api.github.com/repos/o/r/actions/caches?page=2>; rel="next"'},
            ),
            "paginat|next",
        ),
        (_shepherd_resp(200, {"total_count": 2, "actions_caches": [slot_a]}), "total_count|Incomplete"),
    ):
        bad = MagicMock()
        bad.get.return_value = resp
        with pytest.raises(ValueError, match=pattern):
            rotate(bad, "owner/repo", str(slot_a["key"]), state_dir=state_dir)
        bad.delete.assert_not_called()


def test_shepherd_cache_validate_state_files_enforces_max_state_bytes_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import shepherd_cache

    real_limit = getattr(shepherd_cache, "MAX_STATE_BYTES", None)
    monkeypatch.setattr(shepherd_cache, "MAX_STATE_BYTES", 64, raising=False)
    state_file = tmp_path / ".merge-shepherd-scan-history.json"
    state_file.write_text('{"k":"' + ("a" * 56) + '"}', encoding="utf-8")
    assert len(state_file.read_bytes()) == 64 and shepherd_cache.validate_state_files(tmp_path) == [state_file]

    state_file.write_text('{"k":"' + ("a" * 57) + '"}', encoding="utf-8")
    assert len(state_file.read_bytes()) == 65
    for obj, attr in ((shepherd_cache.json, "loads"), (Path, "read_text")):
        monkeypatch.setattr(
            obj, attr, lambda *_a, _n=attr, **_kw: (_ for _ in ()).throw(AssertionError(f"{_n} must not run"))
        )
    session = MagicMock()
    with pytest.raises(ValueError, match="exceeds|size|bytes"):
        shepherd_cache.rotate(session, "owner/repo", "merge-shepherd-scan-v1-slot-a", state_dir=tmp_path)
    session.get.assert_not_called()
    session.delete.assert_not_called()
    assert type(real_limit) is int and real_limit > 0


def test_merge_shepherd_workflow_opts_in_to_the_run_age_guard() -> None:
    """A pass needs a trusted clock, so the scheduled job must opt in to the lookup.

    Without this env the pass refuses to start (exit 5), so dropping it from the
    workflow would silently stop every scheduled sweep (#5205).
    """
    workflow = yaml.safe_load(_WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["shepherd"]["steps"]
    step = next(entry for entry in steps if entry.get("name") == "Merge shepherd pass")
    assert str(step["env"]["MERGE_SHEPHERD_RUN_AGE_GUARD"]).strip() == "1"
    assert "--scan-history" in str(step["run"])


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
    _fresh_run_clock(monkeypatch)
    monkeypatch.setenv("MERGE_SHEPHERD_LIVE", "true")
    monkeypatch.setattr(msp, "observed_at", lambda: datetime(2026, 12, 21, 6, 0, tzinfo=UTC))

    def _stale_holds(**kwargs: object) -> tuple[list[dict[str, object]], str]:
        # The receipt is the read's own stream: one timed-out attempt, then the fresh
        # snapshot that stood in for it.
        guards = kwargs["guards"]
        assert isinstance(guards, list)
        guards.append({"guard": "holds_read", "status": "timeout", "detail": "timeout:10s", "attempt": 1})
        guards.append({"guard": "holds_read", "status": "snapshot", "detail": "timeout:10s", "holds": 1})
        return [_holds_row()], "holds_stale:timeout:10s"

    monkeypatch.setattr(msp, "_resolve_hub_holds", _stale_holds)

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
    # The stale snapshot is telemetry, and the read is recorded as a timeout, with the
    # clock verdict beside it — never as a cancellation (#5205).
    statuses = [(record["guard"], record["status"]) for record in payload["guards"]]
    assert ("run_age_clock", "eligible") in statuses
    assert ("holds_read", "timeout") in statuses
    assert ("actions", "zero") in statuses
    assert "cancel" not in json.dumps(payload["guards"]).lower()


def _incomplete_envelope(_url: str, _token: str) -> list[dict[str, object]]:
    from coordination.merge_shepherd_pass import HoldsEnvelopeError

    raise HoldsEnvelopeError("holds_envelope_missing_holds", {"path": ""})


@pytest.mark.parametrize(
    ("configured", "fetch", "snapshot", "expected_code", "expected_state", "expected_status"),
    [
        (False, None, False, 1, "unavailable", "missing"),
        (True, _unreachable, False, 1, "unavailable", "stale"),
        (True, _incomplete_envelope, False, 1, "unavailable", "stale"),
        (True, _unreachable, True, 3, "read", "stale"),
    ],
    ids=["not-configured", "unreachable", "incomplete-envelope", "snapshot-fallback"],
)
def test_every_hold_refusal_path_calls_no_executor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    configured: bool,
    fetch: object,
    snapshot: bool,
    expected_code: int,
    expected_state: str,
    expected_status: str,
) -> None:
    """Every refusal keeps its receipt and starts no work, in a tolerant mode too."""
    import scripts.merge_shepherd_pass as msp

    monkeypatch.setattr(msp, "observed_at", lambda: datetime(2026, 12, 21, 6, 0, tzinfo=UTC))
    _fresh_run_clock(monkeypatch)
    monkeypatch.setenv("MERGE_SHEPHERD_LIVE", "true")
    monkeypatch.setenv("MERGE_SHEPHERD_HUB_HOLDS", "required")
    for name, value in (("RUNNER_DASHBOARD_URL", "https://hub.example"), ("HUB_FLEET_TOKEN", "tok")):
        if configured:
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    if snapshot:
        snap = tmp_path / "holds-snapshot.json"
        _write_holds_snapshot(snap, fetched_at=datetime.now(UTC), holds=[_holds_row()])
        monkeypatch.setenv("MERGE_SHEPHERD_HOLDS_SNAPSHOT", str(snap))
    else:
        monkeypatch.delenv("MERGE_SHEPHERD_HOLDS_SNAPSHOT", raising=False)
    if fetch is not None:
        monkeypatch.setattr(msp, "_fetch_hub_holds", fetch)
    # The retry defaults are bound at import, so wrap the policy call to skip the backoff.
    real_policy = msp.resolve_hub_holds_policy
    monkeypatch.setattr(
        msp,
        "resolve_hub_holds_policy",
        lambda **kwargs: real_policy(**{**kwargs, "sleep": lambda _seconds: None, "backoff_sec": (0.0,)}),
    )
    msp._HOLDS_READ_LIMITER.clear()

    def _must_not_run(*_a: object, **_k: object) -> object:
        raise AssertionError("a refused hold read must never arm, disarm or scan")

    monkeypatch.setattr(msp, "_arm_via_guard", _must_not_run)
    monkeypatch.setattr(msp, "_disarm_via_guard", _must_not_run)
    monkeypatch.setattr(msp, "run_merge_shepherd_pass", _must_not_run)

    assert msp.main(["--repo-root", str(tmp_path), "--json"]) == expected_code
    payload = json.loads(capsys.readouterr().out)
    hold_read = payload["queue_slo"]["hold_read"]
    assert hold_read["state"] == expected_state
    assert hold_read["status"] == expected_status
    assert payload["armed"] == [] and payload["executed"] == [] and payload["executed_disarms"] == []
    terminals = [
        row
        for row in payload["guards"]
        if row["guard"] == "holds_read" and row["status"] in {"ok", "snapshot", "holds_unavailable", "disabled"}
    ]
    assert len(terminals) == 1, "the receipt keeps exactly one terminal state"
    if fetch is _incomplete_envelope:
        unparseable = next(row for row in payload["guards"] if row.get("status") == "unparseable")
        assert unparseable["received"] == "object(fields=1, holds=absent, path=str)", (
            "the receipt still cites what was received"
        )


def test_pass_deadlines_share_one_origin_and_keep_stricter_limits() -> None:
    import scripts.merge_shepherd_pass as msp

    deadlines = msp.pass_deadlines(100.0)
    adapter = msp.ScanBudget(deadlines.scan, pass_deadline=deadlines.budget)
    # One origin: the adapter holds the scan deadline the loop's last-repo reserve uses
    # and the pass deadline the loop asks it for (#5205).
    assert adapter.deadline == deadlines.scan
    assert adapter.pass_deadline == deadlines.budget
    assert deadlines.action == 100.0 + msp.PASS_TIMEOUT_SEC
    assert deadlines.budget == 100.0 + msp.PASS_WALL_CLOCK_BUDGET_SEC
    assert deadlines.scan < deadlines.action < deadlines.budget


def test_adapter_without_a_pass_deadline_never_reports_exhaustion() -> None:
    import scripts.merge_shepherd_pass as msp

    # A caller that shares only the scan deadline keeps the old behaviour: the per-repo
    # and fleet windows still bound it, and nothing claims a pass deadline it lacks.
    assert msp.ScanBudget(1e9).pass_exhausted() is False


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


def test_a_late_answer_after_the_deadline_is_recorded_and_never_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """The retry wall budget ends the read; a worker answering afterwards is receipt-only.

    The abandoned worker cannot be cancelled, so the answer it eventually produces
    must be recorded as ignored and discarded - never returned as the hold set, and
    never turned into a successful read just because it arrived.
    """
    import coordination.merge_shepherd_pass as backend

    clock = {"t": 0.0}
    timeouts: list[float] = []

    def _times_out_then_answers(_fetch, _url, _token, timeout_sec):
        timeouts.append(timeout_sec)
        clock["t"] += timeout_sec
        done = threading.Event()
        done.set()
        raise backend.HoldFetchTimeout(timeout_sec, done, {"holds": [{"text": "late answer"}]})

    monkeypatch.setattr(backend, "_call_with_timeout", _times_out_then_answers)
    guards: list[dict[str, object]] = []
    holds, err = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_unreachable,
        max_attempts=3,
        timeout_sec=1.0,
        wall_budget_sec=1.5,
        backoff_sec=(0.2,),
        sleep=lambda seconds: clock.__setitem__("t", clock["t"] + seconds),
        monotonic=lambda: clock["t"],
        guards=guards,
    )

    assert timeouts == pytest.approx([1.0, 0.3]), "the second attempt is shortened to the remaining budget"
    assert clock["t"] == pytest.approx(1.5), "the read never runs past its wall budget"
    statuses = [str(record["status"]) for record in guards if record["guard"] == "holds_read"]
    assert statuses.count("timeout") == 2
    assert "late_response_ignored" in statuses
    # The late data is discarded: the result is a failure with no holds, not the answer.
    assert holds == []
    assert err is not None and err.startswith("holds_unavailable:")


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


def test_timed_out_holds_read_is_recorded_as_a_timeout_not_a_cancellation() -> None:
    """A timeout is recorded as ``timeout``, and a late answer is recorded as ignored.

    The worker is abandoned, never cancelled, so neither the guard nor the hold-read
    status may claim a cancellation — and the late answer must not be used as data.
    """
    import coordination.merge_shepherd_pass as backend

    answered = threading.Event()
    hang = threading.Event()
    calls = {"n": 0}
    guards: list[dict[str, object]] = []

    def _slow(_url: str, _token: str) -> list[dict[str, object]]:
        calls["n"] += 1
        if calls["n"] == 1:
            time.sleep(0.05)  # answers after the caller's 20 ms wait
            answered.set()
            return [{"text": "late"}]
        hang.wait(2.0)
        return []

    def _backoff(_seconds: float) -> None:
        answered.wait(1.0)  # the abandoned first worker answers during the backoff

    try:
        holds, err = resolve_hub_holds_policy(
            mode="required",
            dashboard_url="https://hub.example",
            token="tok",
            fetch_holds=_slow,
            max_attempts=2,
            timeout_sec=0.02,
            wall_budget_sec=5.0,
            backoff_sec=(0.001,),
            sleep=_backoff,
            guards=guards,
        )
    finally:
        hang.set()

    statuses = [str(record["status"]) for record in guards if record["guard"] == "holds_read"]
    assert statuses.count("timeout") == 2
    assert "late_response_ignored" in statuses
    assert "cancelled" not in statuses
    assert not any("cancel" in json.dumps(record).lower() for record in guards)
    # The late answer is discarded: the read is a failure, never the late data.
    assert holds == []
    assert err is not None and err.startswith("holds_unavailable:unreachable:")
    hold_read = backend.hold_read_snapshot(err, checked_at="2026-12-21T06:00:00Z")
    assert hold_read["transport"] == "timeout"
    assert "cancel" not in json.dumps(hold_read).lower()


def test_a_late_answer_is_recorded_only_when_observed_at_a_check() -> None:
    """The receipt records a late answer observed at a check, not one still in flight.

    The abandoned worker cannot be joined, so an answer that arrives after the last
    check is discarded unrecorded; nothing may claim a complete late-answer telemetry.
    """
    from coordination.merge_shepherd_pass import HoldFetchTimeout, _record_late_response

    done = threading.Event()
    pending = HoldFetchTimeout(1.0, done, {"holds": [{"text": "late answer"}]})
    guards: list[dict[str, object]] = []
    assert _record_late_response(guards, pending) is False
    assert guards == [], "a still-running worker has not answered, so nothing is recorded"
    done.set()
    assert _record_late_response(guards, pending) is True
    assert [record["status"] for record in guards] == ["late_response_ignored"]


def test_repeated_holds_poll_reuses_the_first_read() -> None:
    """A second poll of the same endpoint inside the window must not re-read it."""
    from coordination.merge_shepherd_pass import HoldReadRateLimiter

    reads: list[str] = []
    clock = {"t": 0.0}

    def _counting(url: str, _token: str) -> list[dict[str, object]]:
        reads.append(url)
        return [_holds_row("held")]

    limiter = HoldReadRateLimiter(window_sec=30.0, monotonic=lambda: clock["t"])
    first_guards: list[dict[str, object]] = []
    second_guards: list[dict[str, object]] = []
    kwargs = {
        "mode": "required",
        "dashboard_url": "https://hub.example",
        "token": "tok",
        "fetch_holds": _counting,
        "sleep": lambda _seconds: None,
        "duplicate_guard": limiter,
    }
    first = resolve_hub_holds_policy(**kwargs, guards=first_guards)
    second = resolve_hub_holds_policy(**kwargs, guards=second_guards)

    assert reads == ["https://hub.example"], "a duplicate poll must not multiply work"
    assert second == first
    assert [record["status"] for record in first_guards] == ["ok"]
    assert [record["status"] for record in second_guards] == ["duplicate_read_suppressed"]

    clock["t"] = 30.0
    resolve_hub_holds_policy(**kwargs, guards=[])
    assert reads == ["https://hub.example"] * 2, "outside the window a fresh read is allowed"


def test_run_age_verdict_pins_eligibility_and_the_boundary() -> None:
    """Eligibility needs a known, acceptable clock — and the boundary is not eligible.

    The boundary side is pinned deliberately: the limit itself is stale, matching the
    holds-snapshot rule (``>=`` the limit is stale) so one pass has one convention.
    """
    from coordination.merge_shepherd_pass import RUN_AGE_MAX_MINUTES, judge_run_age_clock

    now = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)

    inside = judge_run_age_clock(
        enqueued_at=now - (timedelta(minutes=RUN_AGE_MAX_MINUTES) - timedelta(seconds=1)), now=now
    )
    assert inside.eligible is True
    assert inside.status == "eligible"

    boundary = judge_run_age_clock(enqueued_at=now - timedelta(minutes=RUN_AGE_MAX_MINUTES), now=now)
    assert boundary.eligible is False
    assert boundary.status == "queue_stale"
    assert boundary.at_boundary is True
    assert boundary.age_minutes == pytest.approx(RUN_AGE_MAX_MINUTES)

    over = judge_run_age_clock(enqueued_at=now - timedelta(minutes=RUN_AGE_MAX_MINUTES, seconds=1), now=now)
    assert over.status == "queue_stale"
    assert over.at_boundary is False

    future = judge_run_age_clock(enqueued_at=now + timedelta(minutes=5), now=now)
    assert future.eligible is False
    assert future.status == "clock_future"
    assert future.age_minutes is None, "a future stamp is not a measured age of zero"

    for unknown in (None, "", "not-a-timestamp"):
        verdict = judge_run_age_clock(enqueued_at=unknown, now=now)
        assert verdict.eligible is False
        assert verdict.status == "clock_unknown"
        assert verdict.age_minutes is None


def test_run_age_guard_record_carries_the_boundary_and_clock_status() -> None:
    from coordination.merge_shepherd_pass import RUN_AGE_MAX_MINUTES, judge_run_age_clock

    now = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)
    verdict = judge_run_age_clock(enqueued_at=now - timedelta(minutes=RUN_AGE_MAX_MINUTES), now=now)
    record = verdict.to_guard()
    assert record["guard"] == "run_age_clock"
    assert record["status"] == "queue_stale"
    assert record["at_boundary"] is True
    assert record["max_age_minutes"] == RUN_AGE_MAX_MINUTES
    unknown = judge_run_age_clock(enqueued_at=None, now=now).to_guard()
    assert unknown["status"] == "clock_unknown"
    assert unknown["age_minutes"] is None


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


def _fresh_run_clock(monkeypatch: pytest.MonkeyPatch, *, minutes: float = 1.0) -> None:
    """Give ``main`` a known, fresh run clock so the eligibility gate passes (#5205)."""
    import scripts.merge_shepherd_pass as msp

    monkeypatch.setattr(
        msp,
        "resolve_run_created_at",
        lambda: msp.RunAgeStamp(msp.utc_stamp(msp.observed_at() - timedelta(minutes=minutes)), "env"),
    )


def test_main_refuses_to_start_when_the_clock_is_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import scripts.merge_shepherd_pass as msp

    monkeypatch.setattr(msp, "resolve_run_created_at", lambda: msp.RunAgeStamp(None, "unknown", "gh_api_empty"))
    reached: dict[str, bool] = {}

    def _must_not_run(name: str):
        def _guard(*_a: object, **_k: object) -> object:
            reached[name] = True
            raise AssertionError(f"{name} must not run without an eligibility clock")

        return _guard

    for name in ("_resolve_hub_holds", "run_merge_shepherd_pass", "_save_scan_history"):
        monkeypatch.setattr(msp, name, _must_not_run(name))

    rc = msp.main(["--repo-root", str(tmp_path), "--json"])
    # Unknown time is not eligible: its own exit code, never EXIT_OK and never the
    # queue_stale code, because nothing was measured (#5205).
    assert rc == msp.EXIT_CLOCK_UNAVAILABLE == 5
    assert reached == {}
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "clock_unknown"
    assert payload["run_age"]["eligible"] is False
    assert payload["run_age"]["minutes"] is None
    assert payload["run_age"]["queue_wait_is_upper_bound"] is False
    assert payload["run_age"]["unknown_reason"] == "gh_api_empty"
    guard = next(record for record in payload["guards"] if record["guard"] == "run_age_clock")
    assert guard["status"] == "clock_unknown"
    assert payload["armed"] == [] and payload["executed"] == []


def test_main_refuses_a_future_dated_clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    import scripts.merge_shepherd_pass as msp

    monkeypatch.setenv("MERGE_SHEPHERD_ENQUEUED_AT", "2026-12-21T06:05:00Z")
    monkeypatch.setattr(msp, "observed_at", lambda: datetime(2026, 12, 21, 6, 0, tzinfo=UTC))
    monkeypatch.setattr(
        msp,
        "run_merge_shepherd_pass",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("a future stamp is not fresh")),
    )
    rc = msp.main(["--repo-root", str(tmp_path), "--json"])
    # A clock ahead of now is its own refusal, not a clamped "fresh" and not the
    # unreadable-clock code: the two failures need different operator responses (#5205).
    assert rc == msp.EXIT_CLOCK_FUTURE == 6
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "clock_future"
    assert payload["run_age"]["minutes"] is None
    guard = next(record for record in payload["guards"] if record["guard"] == "run_age_clock")
    assert guard["status"] == "clock_future"


def test_completed_pass_records_an_eligible_clock_and_zero_actions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from coordination.merge_shepherd_pass import PassSummary

    import scripts.merge_shepherd_pass as msp

    _fresh_run_clock(monkeypatch)
    summary = PassSummary()
    summary.armed = [{"repo": "D-sorganization/Runner_Dashboard", "pr": 7, "head_sha": "a" * 40, "dry_run": True}]
    monkeypatch.setattr(msp, "run_merge_shepherd_pass", lambda **_kw: summary)
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))

    assert msp.main(["--repo-root", str(tmp_path), "--json", "--dry-run"]) == msp.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    clock = next(record for record in payload["guards"] if record["guard"] == "run_age_clock")
    assert clock["status"] == "eligible"
    actions = next(record for record in payload["guards"] if record["guard"] == "actions")
    # Dry run planned one arm and executed none: the record must say which, so a health
    # consumer can tell "nothing to do" from "could not act" (#5205).
    assert actions["status"] == "zero"
    assert actions["armed"] == 0
    assert actions["planned_armed"] == 1


_BOUNDARY_NOW = datetime(2026, 12, 21, 6, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("stamp", "expected_status", "expected_code"),
    [
        (None, "clock_unknown", 5),
        (_BOUNDARY_NOW + timedelta(minutes=5), "clock_future", 6),
        (_BOUNDARY_NOW - timedelta(minutes=60), "queue_stale", 4),  # > two-interval threshold (#5367)
    ],
    ids=["unknown", "future", "stale"],
)
def test_main_exit_code_names_the_refused_clock_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    stamp: datetime | None,
    expected_status: str,
    expected_code: int,
) -> None:
    """Every refusal state must be readable from the process status alone (#5205).

    A caller that runs the command and inspects ``$?`` — the workflow step, a cron
    wrapper — cannot see the JSON payload, so one shared "not eligible" code would let
    an unknown clock, a future-dated clock and a measured stale queue pass for each
    other. Each is its own state, so each has its own code.
    """
    import scripts.merge_shepherd_pass as msp

    monkeypatch.setattr(
        msp,
        "resolve_run_created_at",
        lambda: msp.RunAgeStamp(stamp, "env" if stamp is not None else "unknown", "" if stamp else "gh_api_empty"),
    )
    monkeypatch.setattr(msp, "observed_at", lambda: _BOUNDARY_NOW)

    def _must_not_run(*_a: object, **_k: object) -> object:
        raise AssertionError("a refused clock must start no work")

    monkeypatch.setattr(msp, "_resolve_hub_holds", _must_not_run)
    monkeypatch.setattr(msp, "run_merge_shepherd_pass", _must_not_run)

    assert msp.main(["--repo-root", str(tmp_path), "--json"]) == expected_code
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == expected_status
    assert payload["run_age"]["eligible"] is False
    assert payload["armed"] == [] and payload["executed"] == []


def test_the_boundary_codes_separate_unknown_future_stale_and_success() -> None:
    """The four outcomes of a pass must not share a status code (#5205)."""
    from coordination.merge_shepherd_pass import QUEUE_STALE_STATUS, RUN_AGE_CLOCK_FUTURE, RUN_AGE_CLOCK_UNKNOWN

    import scripts.merge_shepherd_pass as msp

    codes = {
        "completed scan": msp.EXIT_OK,
        RUN_AGE_CLOCK_UNKNOWN: msp.EXIT_CLOCK_UNAVAILABLE,
        RUN_AGE_CLOCK_FUTURE: msp.EXIT_CLOCK_FUTURE,
        QUEUE_STALE_STATUS: msp.EXIT_QUEUE_STALE,
    }
    assert set(codes) == {"completed scan", RUN_AGE_CLOCK_UNKNOWN, RUN_AGE_CLOCK_FUTURE, QUEUE_STALE_STATUS}
    assert len(set(codes.values())) == len(codes)
    assert codes["completed scan"] == 0
    assert set(codes.values()) == {0, 4, 5, 6}


def test_merge_shepherd_workflow_propagates_an_eligibility_refusal() -> None:
    """The workflow must not turn a refusal into a green step (#5205)."""
    workflow = yaml.safe_load(_WORKFLOW_PATH.read_text(encoding="utf-8"))
    step = next(entry for entry in workflow["jobs"]["shepherd"]["steps"] if entry.get("name") == "Merge shepherd pass")
    assert "continue-on-error" not in step
    script = str(step["run"])
    assert "set -euo pipefail" in script
    for swallow in ("|| true", "|| :", "exit 0", "set +e"):
        assert swallow not in script
    # The pass is the last command, so the step's status is the pass's status.
    logical = [line.strip() for line in script.replace("\\\n", " ").splitlines() if line.strip()]
    assert logical[0] == "set -euo pipefail"
    assert logical[-1].startswith("python3 scripts/merge_shepherd_pass.py")
