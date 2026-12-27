"""Webhook ingest + mirror reads for the claims read model (#4596, epic #4594).

Pins the route contract: HMAC-authenticated ingest (fail closed without a
secret, 401 on a bad signature), delivery-replay dedupe, the per-issue mirror
read exposing source/version/as_of, and the health surface for lag/failure
alerts. No handler shells out to ``gh``: GitHub reads happen only in the
background reconcile.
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

WEBHOOK_PATH = "/api/coordination/claims/webhook"
MIRROR_PATH = "/api/coordination/claims/mirror"
SECRET = "test-claims-webhook-secret"  # pragma: allowlist secret


def _labeled(delivery: str = "d-1") -> tuple[bytes, dict[str, str]]:
    body = json.dumps(
        {
            "action": "labeled",
            "label": {"name": "claim:codex"},
            "issue": {"number": 12, "updated_at": "2026-11-29T10:00:00Z", "state": "open"},
            "repository": {"name": "Tools", "owner": {"login": "D-sorganization"}},
        }
    ).encode("utf-8")
    sig = "sha256=" + hmac.new(SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    headers = {
        "X-Hub-Signature-256": sig,
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": delivery,
    }
    return body, headers


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    import identity
    from coordination import claims_mirror as mirror
    from routers import claims_mirror as router_mod
    from server import app

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("CLAIMS_MIRROR_DB", str(tmp_path / "mirror.sqlite3"))
    monkeypatch.setenv("CLAIMS_MIRROR_REPLAY_DB", str(tmp_path / "replay.db"))
    mirror.reset_mirror_store()
    monkeypatch.setattr(router_mod, "_replay_store", None)
    app.dependency_overrides[identity.require_coordination_reader] = lambda: "fleet-peer"
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.pop(identity.require_coordination_reader, None)
    mirror.reset_mirror_store()
    monkeypatch.setattr(router_mod, "_replay_store", None)


def _post(client: TestClient, body: bytes, headers: dict[str, str]) -> Any:
    return client.post(WEBHOOK_PATH, content=body, headers=headers)


def test_webhook_without_secret_fails_closed(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET")
    body, headers = _labeled()
    assert _post(client, body, headers).status_code == 503


def test_webhook_rejects_bad_signature(client: TestClient) -> None:
    body, headers = _labeled()
    headers["X-Hub-Signature-256"] = "sha256=" + "0" * 64
    assert _post(client, body, headers).status_code == 401
    assert client.get(f"{MIRROR_PATH}?repo=Tools&issue=12").json()["found"] is False


def test_signed_delivery_updates_mirror(client: TestClient) -> None:
    body, headers = _labeled()
    resp = _post(client, body, headers)
    assert resp.status_code == 202, resp.text
    assert resp.json()["applied"] == 1
    row = client.get(f"{MIRROR_PATH}?repo=Tools&issue=12").json()
    assert row["found"] is True
    assert (row["agent"], row["held"], row["source"], row["version"]) == ("codex", True, "webhook", 1)
    assert row["as_of"] > 0


def test_replayed_delivery_is_not_applied_twice(client: TestClient) -> None:
    body, headers = _labeled(delivery="d-dup")
    assert _post(client, body, headers).json()["applied"] == 1
    second = _post(client, body, headers)
    assert second.status_code == 202 and second.json()["accepted"] is False
    assert client.get(f"{MIRROR_PATH}?repo=Tools&issue=12").json()["version"] == 1


def test_irrelevant_delivery_accepted_without_write(client: TestClient) -> None:
    body, headers = _labeled(delivery="d-2")
    parsed = json.loads(body)
    parsed["label"]["name"] = "type:task"
    raw = json.dumps(parsed).encode("utf-8")
    headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    resp = _post(client, raw, headers)
    assert resp.status_code == 202 and resp.json()["applied"] == 0
    assert client.get(f"{MIRROR_PATH}?repo=Tools&issue=12").json()["found"] is False


def test_health_reports_freshness(client: TestClient) -> None:
    body, headers = _labeled()
    _post(client, body, headers)
    health = client.get(f"{MIRROR_PATH}/health").json()
    assert health["ok"] is True
    assert health["consecutive_failures"] == 0
    assert set(health["alerts"]) == set()


@pytest.mark.parametrize("bad", ["0", str(2**63), "9" * 5000], ids=["zero", "overflow", "long"])
def test_pr_delivery_preserves_valid_references_around_bad_issue_numbers(client: TestClient, bad: str) -> None:
    body, headers = _labeled()
    payload = json.loads(body)
    payload["action"] = "opened"
    payload["pull_request"] = {
        "title": "Fixes #12",
        "body": f"Closes #{bad}\nResolves #{2**63 - 1}",
        "updated_at": "2026-11-29T10:00:00Z",
        "user": {"login": "codex-bot"},
    }
    raw = json.dumps(payload).encode()
    headers["X-GitHub-Event"] = "pull_request"
    headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()

    response = _post(client, raw, headers)
    assert response.status_code == 202, response.text
    assert response.json() == {"accepted": True, "events": 2, "applied": 2}
    for issue in (12, 2**63 - 1):
        assert client.get(f"{MIRROR_PATH}?repo=Tools&issue={issue}").json()["held"] is True
    assert _post(client, raw, headers).json()["accepted"] is False
