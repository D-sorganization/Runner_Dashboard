"""Coordination reads fail closed when HUB_FLEET_TOKEN is unset.

Expert Panel th_25f407b2adca issue #11 / GitHub #4850. Fleet telemetry may stay
reachable without a token; coordination claims, jobs, sessions, and briefings
must not.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

_TAILNET = ("100.64.0.9", 51000)
_HARNESS_FLEET_TOKEN = "coord-test-fleet-token"  # pragma: allowlist secret


def open_tailnet_client(
    monkeypatch: pytest.MonkeyPatch,
    peer: tuple[str, int] = _TAILNET,
) -> TestClient:
    """Tailnet client that presents the harness fleet token.

    Coordination reads fail closed when ``HUB_FLEET_TOKEN`` is unset. Business
    tests call this after ``coordination_fake_rm.install``, which clears the token.
    """
    monkeypatch.setenv("HUB_FLEET_TOKEN", _HARNESS_FLEET_TOKEN)
    from server import app  # noqa: PLC0415

    return TestClient(
        app,
        raise_server_exceptions=False,
        client=peer,
        headers={"Authorization": f"Bearer {_HARNESS_FLEET_TOKEN}"},
    )


def _tailnet_client() -> TestClient:
    from server import app  # noqa: PLC0415

    return TestClient(app, raise_server_exceptions=False, client=_TAILNET)


def test_unset_fleet_token_rejects_tailnet_coordination_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unauthenticated tailnet caller must not read coordination data when the token is unset."""
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "0")

    response = _tailnet_client().get("/api/coordination/sessions")

    assert response.status_code == 401


def test_configured_fleet_token_still_authorizes_coordination_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A matching fleet bearer remains a coordination reader when the token is configured."""
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "0")

    response = _tailnet_client().get(
        "/api/coordination/sessions",
        headers={"Authorization": "Bearer the-fleet-token"},
    )

    assert response.status_code not in (401, 403)
