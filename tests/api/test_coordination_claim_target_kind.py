"""HTTP contract for the typed lease key space (#5301): tokens fence per kind,
and malformed kinds never reach the store."""

from __future__ import annotations

import pytest
from coordination import claims as claims_mod
from coordination_fake_rm import FakeRM, bot, claim_status, install, lease_result, release_result
from fastapi.testclient import TestClient

_HEADERS = {"Authorization": "Bearer bot-token", "X-Requested-With": "XMLHttpRequest"}
_KEY = {"repo": "Tools", "issue": 12, "agent": "codex", "session": "codex-12"}
_RELEASE = "/api/coordination/claims/release"


@pytest.fixture()
def rm(tmp_path, monkeypatch) -> FakeRM:
    yield from install(tmp_path, monkeypatch, {"bot-token": bot("agent-codex")}, "Tools")


@pytest.fixture()
def client(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    monkeypatch.setattr(claims_mod, "evidence_fetch", lambda _path: [])
    monkeypatch.setattr(claims_mod, "classify_release_reason", lambda *_a, **_k: "completed")
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result())
    rm.respond("release_agent_lease", release_result())
    return open_tailnet_client(monkeypatch, ("100.64.0.9", 51000))


def _claim(client: TestClient, kind: str | None = None) -> int:
    body = _KEY if kind is None else {**_KEY, "kind": kind}
    claimed = client.post("/api/coordination/claims", json=body, headers=_HEADERS)
    assert claimed.status_code == 200, claimed.text
    return int(claimed.json()["lease_token"])


def _release_count(rm: FakeRM) -> int:
    return sum(name == "release_agent_lease" for name, _argv in rm.calls())


def test_issue_and_pr_claims_fence_independently(rm: FakeRM, client: TestClient) -> None:
    """Key-space epochs advance apart, then a borrowed token is refused before GitHub."""
    _claim(client)
    pr_token = _claim(client, "pr")
    released = client.post(_RELEASE, json={**_KEY, "lease_token": 1}, headers=_HEADERS)
    assert released.status_code == 200, released.text
    issue_token = _claim(client)  # same session's newer issue epoch
    assert issue_token == 2
    before = _release_count(rm)
    stale = client.post(_RELEASE, json={**_KEY, "kind": "pr", "lease_token": issue_token}, headers=_HEADERS)
    assert stale.status_code == 409
    assert stale.json()["detail"]["reason"] == "stale lease token"
    assert _release_count(rm) == before
    pr_release = client.post(_RELEASE, json={**_KEY, "kind": "pr", "lease_token": pr_token}, headers=_HEADERS)
    assert pr_release.status_code == 200, pr_release.text
    assert client.post(_RELEASE, json={**_KEY, "lease_token": issue_token}, headers=_HEADERS).status_code == 200


def test_claim_response_names_the_kind(client: TestClient) -> None:
    claimed = client.post("/api/coordination/claims", json={**_KEY, "kind": "pr"}, headers=_HEADERS)
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["kind"] == "pr"
    default = client.post("/api/coordination/claims", json={**_KEY, "intent": "review"}, headers=_HEADERS)
    assert default.json()["kind"] == "issue"


@pytest.mark.parametrize("kind", ["pull", "", "ISSUE?", True, 5, None])
def test_malformed_kind_is_422(client: TestClient, kind: object) -> None:
    assert client.post("/api/coordination/claims", json={**_KEY, "kind": kind}, headers=_HEADERS).status_code == 422
    assert client.post(_RELEASE, json={**_KEY, "kind": kind}, headers=_HEADERS).status_code == 422
