"""Work-request adapters and failure outcomes, without running any actions."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from typing import Any
from unittest.mock import Mock, call, sentinel

import pytest
from identity import Principal
from staff.actions import ActionRegistry, ActionResult
from staff.conversations import ConversationStore
from staff.work_items import WorkItemStore
from staff.work_requests import REQUEST_KINDS, RequestRejectedError, RequestTarget, WorkRequest

from staff import work_requests

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("kind", "target"),
    [
        ("ci.remediate", {"run_id": 2}),
        ("issue.act", {"issue": 4}),
        ("pr.act", {"pr": 5}),
        ("code_request.dispatch", {"ref": "main"}),
        ("assessment.run", {}),
    ],
)
def test_repo_scoped_requests_reject_whitespace(kind: str, target: dict[str, Any]) -> None:
    req = WorkRequest(kind=kind, target=RequestTarget(repo="  ", **target), prompt="Review")

    with pytest.raises(RequestRejectedError, match="needs a repo"):
        REQUEST_KINDS[kind].build_params(req)


@pytest.mark.parametrize(
    ("kind", "target", "message"),
    [
        ("ci.remediate", {"ref": "main", "run_id": 2}, "does not accept ref"),
        ("ci.remediate", {}, "needs a run_id or a prompt"),
        ("issue.act", {"issue": 4, "prs": [5]}, "does not accept pr targets"),
        ("issue.act", {"issue": 4, "run_id": 2}, "does not accept run_id"),
        ("issue.act", {}, "needs an issue target"),
        ("pr.act", {"pr": 5, "issues": [4]}, "does not accept issue targets"),
        ("pr.act", {"pr": 5, "ref": "main"}, "does not accept run_id, ref"),
        ("pr.act", {}, "needs a pr target"),
        ("code_request.dispatch", {"ref": "main", "issue": 4}, "does not accept issue"),
        ("code_request.dispatch", {"ref": "  "}, "needs a prompt or a ref"),
        ("assessment.run", {"ref": "main"}, "only accepts repo"),
    ],
)
def test_incompatible_or_missing_target(kind: str, target: dict[str, Any], message: str) -> None:
    req = WorkRequest(kind=kind, target=RequestTarget(repo="sample", **target), prompt="  ")

    with pytest.raises(RequestRejectedError, match=message):
        REQUEST_KINDS[kind].build_params(req)


@pytest.mark.parametrize("option", ["role", "profile_id"])
def test_assessment_rejects_staff_options(option: str) -> None:
    req = WorkRequest.model_validate({"kind": "assessment.run", "target": {"repo": "sample"}, option: "custom"})

    with pytest.raises(RequestRejectedError, match="does not accept profile_id or role"):
        REQUEST_KINDS[req.kind].build_params(req)


def test_code_request_distinguishes_no_standards_from_profile_defaults() -> None:
    req = WorkRequest(kind="code_request.dispatch", target=RequestTarget(repo="sample", ref="main"))
    explicit = WorkRequest(kind=req.kind, target=req.target, standards=[])
    build = REQUEST_KINDS[req.kind].build_params

    assert "standards" not in build(req)
    assert build(explicit)["standards"] == []


def test_first_request_reuses_thread_created_by_concurrent_request(operator_principal: Principal) -> None:
    store = Mock(spec=ConversationStore)
    store.get_thread.side_effect = [None, sentinel.concurrent_thread]
    store.create_thread.side_effect = sqlite3.IntegrityError("duplicate thread")

    assert work_requests.requests_thread(store, operator_principal) is sentinel.concurrent_thread
    store.create_thread.assert_called_once()
    thread_id = store.create_thread.call_args.kwargs["thread_id"]
    assert store.get_thread.call_args_list == [call(thread_id), call(thread_id)]


@pytest.mark.parametrize(
    ("failure", "status"),
    [("invalid_params", 422), ("bridge_unavailable", 503), ("peer_unreachable", 503), ("other", 502), (None, 502)],
)
def test_failed_preview_returns_classified_error_without_recording(
    monkeypatch: pytest.MonkeyPatch, operator_principal: Principal, failure: str | None, status: int
) -> None:
    req = WorkRequest(kind="staff.dispatch", role="reviewer", prompt="Review", dry_run=True)
    action = work_requests.ACTION_REGISTRY.get(req.kind)
    assert action is not None
    preview = Mock(return_value=ActionResult(success=False, failure_class=failure, error="preview unavailable"))
    registry = ActionRegistry()
    registry.register(replace(action, executor=preview))
    monkeypatch.setattr(work_requests, "ACTION_REGISTRY", registry)
    store, items = Mock(spec=ConversationStore), Mock(spec=WorkItemStore)

    outcome = work_requests.submit_request(req, operator_principal, store, items)

    preview.assert_called_once()
    params, context = preview.call_args.args
    assert context.dry_run and context.caller == operator_principal
    assert (outcome.state, outcome.http_status) == ("failed", status)
    assert outcome.body == {
        "state": "failed",
        "kind": req.kind,
        "action": action.name,
        "risk": action.risk_class,
        "params": params,
        "failure_class": failure,
        "error": "preview unavailable",
    }
    assert store.mock_calls == items.mock_calls == []
