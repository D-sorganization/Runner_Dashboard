"""Raw GitHub deliveries for the merge_group / red-main responder (#4920).

The adapter is pure: one decoded delivery in, one validated ``FailureEvent``
with its typed ``Classification`` out (or ``None`` when the delivery needs no
response). Every accepted classification is one of the four typed categories.
"""

from __future__ import annotations

from typing import Any

import pytest
from coordination.ejection_events import FAILURE_CATEGORIES, parse_failure_delivery
from coordination.ejection_responder import ContractError

_HEAD = "c" * 40
_OTHER_HEAD = "d" * 40
_REPO = {"name": "Runner_Dashboard", "full_name": "D-sorganization/Runner_Dashboard"}


def _merge_group(action: str = "failed_checks", **group: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": action,
        "repository": _REPO,
        "merge_group": {
            "head_sha": _HEAD,
            "head_ref": f"gh-readonly-queue/main/pr-7-{_HEAD}",
            "base_ref": "refs/heads/main",
            "head_commit": {
                "id": _HEAD,
                "message": "Merge pull request #7 from D-sorganization/fix/thing",
                "timestamp": "2026-12-08T10:00:00Z",
            },
        },
    }
    payload["merge_group"].update(group)
    return payload


def _workflow_run(conclusion: str = "failure", **run: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "completed",
        "repository": _REPO,
        "workflow_run": {
            "id": 9001,
            "name": "CI",
            "head_branch": "main",
            "head_sha": _HEAD,
            "conclusion": conclusion,
            "event": "push",
            "html_url": "https://github.com/D-sorganization/Runner_Dashboard/actions/runs/9001",
            "display_title": "fix: something",
            "run_attempt": 1,
            "updated_at": "2026-12-08T10:05:00Z",
            "pull_requests": [],
        },
    }
    payload["workflow_run"].update(run)
    return payload


def _check_suite(conclusion: str = "failure", **suite: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "completed",
        "repository": _REPO,
        "check_suite": {
            "id": 7001,
            "head_branch": "main",
            "head_sha": _HEAD,
            "status": "completed",
            "conclusion": conclusion,
            "app": {"name": "GitHub Actions", "slug": "github-actions"},
            "updated_at": "2026-12-08T10:06:00Z",
            "pull_requests": [],
        },
    }
    payload["check_suite"].update(suite)
    return payload


@pytest.mark.parametrize("action", ["failed_checks", "destroyed"])
def test_merge_group_ejection_is_ingested(action: str) -> None:
    found = parse_failure_delivery("merge_group", _merge_group(action))
    assert found is not None
    assert found.event.source == "merge_group"
    assert found.event.action == action
    assert found.event.repo == "Runner_Dashboard"
    assert found.event.head_oid == _HEAD
    assert found.event.branch.startswith("gh-readonly-queue/main/pr-7")
    assert found.event.evidence[0].job_name == "merge_group"
    assert "Merge pull request #7" in found.event.evidence[0].log_excerpt
    assert found.classification.category in FAILURE_CATEGORIES


def test_merge_group_checks_requested_is_ignored() -> None:
    assert parse_failure_delivery("merge_group", _merge_group("checks_requested")) is None


def test_red_main_workflow_run_is_ingested_and_classified() -> None:
    found = parse_failure_delivery("workflow_run", _workflow_run())
    assert found is not None
    assert found.event.source == "workflow_run"
    assert found.event.action == "completed"
    assert found.event.branch == "main"
    assert found.event.evidence[0].job_name == "CI"
    assert found.classification.category == "real_test"


def test_workflow_timeout_classifies_as_timeout() -> None:
    found = parse_failure_delivery("workflow_run", _workflow_run("timed_out"))
    assert found is not None
    assert found.classification.category == "timeout"


def test_workflow_flake_evidence_classifies_as_flake() -> None:
    found = parse_failure_delivery("workflow_run", _workflow_run(display_title="flaky test: connection reset"))
    assert found is not None
    assert found.classification.category == "flake"


def test_identity_workflow_classifies_as_identity_check() -> None:
    found = parse_failure_delivery("workflow_run", _workflow_run(name="Noreply identity guard"))
    assert found is not None
    assert found.classification.category == "identity_check"


def test_feature_branch_and_green_runs_are_ignored() -> None:
    assert parse_failure_delivery("workflow_run", _workflow_run(head_branch="feature/x")) is None
    assert parse_failure_delivery("workflow_run", _workflow_run("success")) is None


def test_check_suite_failure_on_main_is_ingested() -> None:
    found = parse_failure_delivery("check_suite", _check_suite())
    assert found is not None
    assert found.event.source == "check_suite"
    assert found.event.head_oid == _HEAD
    assert found.event.evidence[0].job_name == "GitHub Actions"


def test_check_suite_success_and_feature_branch_are_ignored() -> None:
    assert parse_failure_delivery("check_suite", _check_suite("success")) is None
    assert parse_failure_delivery("check_suite", _check_suite(head_branch="feature/x")) is None


def test_unknown_event_and_repo_less_payload_are_ignored() -> None:
    assert parse_failure_delivery("push", {"repository": _REPO}) is None
    assert parse_failure_delivery("workflow_run", {"action": "completed", "workflow_run": {"head_sha": _HEAD}}) is None


def test_invalid_head_is_ignored() -> None:
    assert parse_failure_delivery("merge_group", _merge_group(head_sha="not-a-sha")) is None
    assert parse_failure_delivery("workflow_run", _workflow_run(head_sha="")) is None


def test_event_id_is_deterministic_and_distinct_per_event() -> None:
    first = parse_failure_delivery("workflow_run", _workflow_run())
    again = parse_failure_delivery("workflow_run", _workflow_run())
    other = parse_failure_delivery("workflow_run", _workflow_run(head_sha=_OTHER_HEAD))
    assert first is not None
    assert again is not None
    assert other is not None
    assert first.event.event_id == again.event.event_id
    assert first.event.event_id != other.event.event_id
    assert "\n" not in first.event.event_id


def test_event_id_does_not_depend_on_volatile_sender_fields() -> None:
    payload = _workflow_run()
    redelivered = {**payload, "sender": {"login": "someone-else"}}
    first = parse_failure_delivery("workflow_run", payload)
    again = parse_failure_delivery("workflow_run", redelivered)
    assert first is not None
    assert again is not None
    assert first.event.event_id == again.event.event_id


def test_non_mapping_payload_is_a_contract_error() -> None:
    with pytest.raises(ContractError):
        parse_failure_delivery("merge_group", [])  # type: ignore[arg-type]


def test_blank_event_name_is_a_contract_error() -> None:
    with pytest.raises(ContractError):
        parse_failure_delivery("  ", _merge_group())
