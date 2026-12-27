"""HTTP contract for the issue lease token (#5301)."""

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


def test_claim_returns_a_token_and_a_stale_release_is_409(rm: FakeRM, client: TestClient) -> None:
    claimed = client.post("/api/coordination/claims", json=_KEY, headers=_HEADERS)
    assert claimed.status_code == 200, claimed.text
    token = claimed.json()["lease_token"]

    stale = client.post(_RELEASE, json={**_KEY, "lease_token": token + 1}, headers=_HEADERS)
    assert stale.status_code == 409
    assert stale.json()["detail"]["reason"] == "stale lease token"
    assert "release_agent_lease" not in [name for name, _argv in rm.calls()]

    released = client.post(_RELEASE, json={**_KEY, "lease_token": token}, headers=_HEADERS)
    assert released.status_code == 200, released.text


@pytest.mark.parametrize("token", [0, -1, "x"])
def test_malformed_token_is_422(client: TestClient, token: object) -> None:
    assert client.post(_RELEASE, json={**_KEY, "lease_token": token}, headers=_HEADERS).status_code == 422


@pytest.mark.parametrize("token", [True, 1.0, "1"])
def test_forged_token_type_is_422_and_keeps_the_lease(rm: FakeRM, client: TestClient, token: object) -> None:
    claimed = client.post("/api/coordination/claims", json=_KEY, headers=_HEADERS)
    assert claimed.json()["lease_token"] == 1

    forged = client.post(_RELEASE, json={**_KEY, "lease_token": token}, headers=_HEADERS)
    assert forged.status_code == 422, forged.text
    assert "release_agent_lease" not in [name for name, _argv in rm.calls()]

    # The lease is still held: its real token releases it.
    released = client.post(_RELEASE, json={**_KEY, "lease_token": 1}, headers=_HEADERS)
    assert released.status_code == 200, released.text


@pytest.mark.parametrize("issue", ["12", 12.0])
def test_forged_issue_type_is_422_and_keeps_the_lease(rm: FakeRM, client: TestClient, issue: object) -> None:
    claimed = client.post("/api/coordination/claims", json=_KEY, headers=_HEADERS)
    assert claimed.status_code == 200, claimed.text

    forged = client.post(_RELEASE, json={**_KEY, "issue": issue, "lease_token": 1}, headers=_HEADERS)
    assert forged.status_code == 422, forged.text
    assert "release_agent_lease" not in [name for name, _argv in rm.calls()]

    released = client.post(_RELEASE, json={**_KEY, "lease_token": 1}, headers=_HEADERS)
    assert released.status_code == 200, released.text


@pytest.mark.parametrize(
    ("path", "extra"),
    [
        ("claims", {}),
        ("claims/release", {"lease_token": 1}),
        ("jobs/claim", {}),
        ("jobs/release", {"fence": 1}),
        ("jobs/heartbeat", {"fence": 1}),
    ],
)
def test_oversized_issue_rejected_before_remote_write(
    client: TestClient, rm: FakeRM, path: str, extra: dict[str, int]
) -> None:
    body = {"repo": "Tools", "session": "codex-12", "issue": 2**63, **extra}
    response = client.post(f"/api/coordination/{path}", json=body, headers=_HEADERS)
    assert response.status_code == 422, response.text
    assert response.json()["detail"].startswith("body.issue:")
    assert not rm.calls()


@pytest.mark.parametrize("path", ["claims", "claims/live", "claims/mirror"])
@pytest.mark.parametrize("issue", [str(2**63), "1.0", "1_0", " 1"])
def test_invalid_issue_rejected_before_claim_lookup(client: TestClient, rm: FakeRM, path: str, issue: str) -> None:
    response = client.get(f"/api/coordination/{path}", params={"repo": "Tools", "issue": issue})
    assert response.status_code == 422, response.text
    assert response.json()["detail"].startswith("query.issue:")
    assert not rm.calls()


@pytest.mark.parametrize("path", ["claims", "claims/live", "claims/mirror"])
def test_largest_decimal_issue_is_a_valid_query(client: TestClient, path: str) -> None:
    response = client.get(f"/api/coordination/{path}", params={"repo": "Tools", "issue": str(2**63 - 1)})
    assert response.status_code == 200, response.text


def test_largest_issue_round_trips_through_claim_and_release(client: TestClient) -> None:
    key = {**_KEY, "issue": 2**63 - 1}
    claimed = client.post("/api/coordination/claims", json=key, headers=_HEADERS)
    assert claimed.status_code == 200, claimed.text
    released = client.post(_RELEASE, json={**key, "lease_token": claimed.json()["lease_token"]}, headers=_HEADERS)
    assert released.status_code == 200, released.text
