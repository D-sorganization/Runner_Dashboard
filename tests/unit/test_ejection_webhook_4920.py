"""Signed GitHub webhook entry for the ejection responder (#4920).

Pins the receiver contract: HMAC-authenticated ingest (fail closed without a
secret, 401 on a bad signature), raw delivery -> ``FailureEvent``
normalisation, delivery idempotency, the kill switch, and the CSRF/perimeter
exemption. Every request here omits ``X-Requested-With`` on purpose: a 202 is
only possible while the route stays on the webhook exempt list. No handler
shells out to ``gh``: the default issue sink is the ledger.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

WEBHOOK_PATH = "/api/coordination/ejection/webhook"
SECRET = "test-ejection-webhook-secret"  # pragma: allowlist secret
HEAD = "a" * 40


def _merge_group(action: str = "failed_checks", head: str = HEAD) -> dict[str, Any]:
    return {
        "action": action,
        "merge_group": {
            "head_sha": head,
            "head_ref": "gh-readonly-queue/main/pr-77-abc",
            "base_ref": "main",
            "head_commit": {
                "message": "Merge pull request #77 from D-sorganization/qwen/77-x",
                "timestamp": "2026-12-08T10:00:00Z",
            },
        },
        "repository": {"name": "Runner_Dashboard", "full_name": "D-sorganization/Runner_Dashboard"},
    }


def _workflow_run(conclusion: str = "failure", branch: str = "main") -> dict[str, Any]:
    return {
        "action": "completed",
        "workflow_run": {
            "id": 123,
            "name": "CI Standard",
            "head_branch": branch,
            "head_sha": HEAD,
            "conclusion": conclusion,
            "event": "push",
            "run_attempt": 1,
            "display_title": "ci: main is red",
            "html_url": "https://github.com/D-sorganization/Runner_Dashboard/actions/runs/123",
            "updated_at": "2026-12-08T10:05:00Z",
        },
        "repository": {"name": "Runner_Dashboard", "full_name": "D-sorganization/Runner_Dashboard"},
    }


def _body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _headers(body: bytes, event: str = "merge_group", secret: str = SECRET) -> dict[str, str]:
    signature = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": signature, "X-GitHub-Event": event, "Content-Type": "application/json"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from server import app

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("DASHBOARD_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("RESPONDER_CANARY_REPOS", "Runner_Dashboard")
    monkeypatch.delenv("RD_RESPONDER_KILL", raising=False)
    monkeypatch.delenv("EJECTION_ISSUE_SINK", raising=False)
    yield TestClient(app, raise_server_exceptions=False)


def _post(client: TestClient, body: bytes, headers: dict[str, str]) -> Any:
    return client.post(WEBHOOK_PATH, content=body, headers=headers)


def test_webhook_without_secret_fails_closed(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET")
    body = _body(_merge_group())
    assert _post(client, body, _headers(body)).status_code == 503


def test_webhook_rejects_bad_signature(client: TestClient) -> None:
    body = _body(_merge_group())
    headers = _headers(body)
    headers["X-Hub-Signature-256"] = "sha256=" + "0" * 64
    assert _post(client, body, headers).status_code == 401


def test_invalid_json_is_400(client: TestClient) -> None:
    body = b"{not json"
    assert _post(client, body, _headers(body)).status_code == 400


def test_missing_event_header_is_422(client: TestClient) -> None:
    body = _body(_merge_group())
    headers = _headers(body)
    headers.pop("X-GitHub-Event")
    assert _post(client, body, headers).status_code == 422


def test_signed_merge_group_delivery_opens_one_issue_and_lane(client: TestClient) -> None:
    body = _body(_merge_group())
    resp = _post(client, body, _headers(body))
    assert resp.status_code == 202, resp.text
    data = resp.json()
    assert data["accepted"] is True
    decision = data["decision"]
    assert decision["decision"] == "dispatched"
    assert decision["issue_number"] == 1
    assert decision["lane_id"]
    assert decision["audit"]["category"] == "real_test"
    assert decision["audit"]["head_oid"] == HEAD


def test_redelivery_replays_without_a_second_issue_or_lane(client: TestClient) -> None:
    body = _body(_merge_group())
    headers = _headers(body)
    first = _post(client, body, headers).json()["decision"]
    second = _post(client, body, headers).json()["decision"]
    assert first["decision"] == "dispatched"
    assert second["decision"] == "replay"
    assert (second["issue_number"], second["lane_id"]) == (first["issue_number"], first["lane_id"])


def test_failed_red_main_workflow_run_is_ingested(client: TestClient) -> None:
    body = _body(_workflow_run())
    resp = _post(client, body, _headers(body, event="workflow_run"))
    assert resp.status_code == 202, resp.text
    decision = resp.json()["decision"]
    assert decision["decision"] == "dispatched"
    assert decision["audit"]["category"] == "real_test"


def test_non_ejection_delivery_is_not_accepted(client: TestClient) -> None:
    body = _body({"ref": "refs/heads/main", "repository": {"name": "Runner_Dashboard"}})
    resp = _post(client, body, _headers(body, event="push"))
    assert resp.status_code == 202
    assert resp.json() == {"accepted": False, "reason": "event is not an ejection trigger"}


def test_killed_responder_writes_nothing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RD_RESPONDER_KILL", "1")
    body = _body(_merge_group())
    resp = _post(client, body, _headers(body))
    assert resp.status_code == 202
    decision = resp.json()["decision"]
    assert decision["decision"] == "killed"
    assert decision["issue_number"] is None
    assert decision["lane_id"] is None


def test_webhook_path_is_exempt_from_operator_perimeter() -> None:
    from middleware import is_auth_exempt

    assert is_auth_exempt(WEBHOOK_PATH)
