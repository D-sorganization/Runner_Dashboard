"""Every inbound fleet-bearer gate must accept the bearer the hub actually sends.

Issue #4850 is a trim-mismatch between the outbound producer and the inbound
compares. `proxy_utils.fleet_auth_headers()` strips `HUB_FLEET_TOKEN` before it
goes on the wire, so a gate that compares the raw environment value rejects the
hub's own bearer, and a whitespace-only token stops meaning "unset". These tests
pin the invariant across every gate so a raw compare cannot be re-introduced.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from proxy_utils import fleet_auth_headers

_PADDED_TOKEN = "  the-fleet-token  "  # pragma: allowlist secret
_REMOTE_CLIENT = ("100.64.0.9", 51000)


def _gate_dependency(gate_name: str) -> Callable[..., object]:
    if gate_name == "identity.require_fleet_peer":
        from identity import require_fleet_peer

        return require_fleet_peer
    if gate_name == "routers.library.require_library_peer":
        from routers.library import require_library_peer

        return require_library_peer
    if gate_name == "routers.agent_bus.fleet_or_writer":
        from routers.agent_bus import _fleet_or_writer

        return _fleet_or_writer
    if gate_name == "staff.dispatch_auth.require_staff_run_dispatch":
        from staff.dispatch_auth import require_staff_run_dispatch

        return require_staff_run_dispatch()
    raise AssertionError(f"unknown gate {gate_name}")


_GATES = sorted(
    [
        "identity.require_fleet_peer",
        "routers.library.require_library_peer",
        "routers.agent_bus.fleet_or_writer",
        "staff.dispatch_auth.require_staff_run_dispatch",
    ]
)


def _client(gate_name: str) -> TestClient:
    dependency = _gate_dependency(gate_name)
    app = FastAPI()

    @app.get("/probe")
    def probe(caller=Depends(dependency)):  # noqa: B008
        principal = caller[0] if isinstance(caller, tuple) else caller
        return {"id": getattr(principal, "id", caller)}

    return TestClient(app, client=_REMOTE_CLIENT, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _no_loopback_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHBOARD_LOOPBACK_AUTH", raising=False)


@pytest.mark.unit
@pytest.mark.parametrize("gate_name", _GATES)
def test_the_producers_bearer_is_accepted_by_every_gate(monkeypatch: pytest.MonkeyPatch, gate_name: str) -> None:
    """A padded `HUB_FLEET_TOKEN` must still authenticate the bearer the hub sends."""
    monkeypatch.setenv("HUB_FLEET_TOKEN", _PADDED_TOKEN)
    headers = fleet_auth_headers()
    assert headers == {"Authorization": "Bearer the-fleet-token"}  # pragma: allowlist secret

    resp = _client(gate_name).get("/probe", headers=headers)
    assert resp.status_code == 200, (gate_name, resp.status_code, resp.text)


@pytest.mark.unit
@pytest.mark.parametrize("gate_name", _GATES)
def test_whitespace_only_token_authenticates_nothing(monkeypatch: pytest.MonkeyPatch, gate_name: str) -> None:
    """A whitespace-only `HUB_FLEET_TOKEN` is unset, so a blank bearer cannot pass.

    Gates that are deliberately tailnet-public while unset (#4851) may still answer,
    but never as an authenticated fleet peer.
    """
    monkeypatch.setenv("HUB_FLEET_TOKEN", "   ")

    resp = _client(gate_name).get("/probe", headers={"Authorization": "Bearer    "})
    if resp.status_code == 200:
        assert resp.json()["id"] != "fleet-peer", (gate_name, resp.text)


@pytest.mark.unit
@pytest.mark.parametrize("gate_name", _GATES)
def test_wrong_bearer_is_still_rejected(monkeypatch: pytest.MonkeyPatch, gate_name: str) -> None:
    """Negative control: trimming must not degrade into an accept-all compare."""
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret

    resp = _client(gate_name).get("/probe", headers={"Authorization": "Bearer wrong-token"})
    assert resp.status_code != 200, (gate_name, resp.text)
