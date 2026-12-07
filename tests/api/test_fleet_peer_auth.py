"""Intra-fleet authentication tests for hub-reachable fleet routes (issue #922).

Before #922 the HUB_FLEET_TOKEN existed only in documentation and as a header
spokes sent into the void — the hub never validated it, and proxied fleet-read
routes had no auth dependency at all, so the fleet trust boundary did not exist
in code.

`require_fleet_peer` enforces the #4851 policy split: when HUB_FLEET_TOKEN is
set, a caller must present either a valid principal, `Authorization: Bearer
<HUB_FLEET_TOKEN>` (constant-time compare), or an enabled loopback GET; when the
token is unset, non-coordination fleet telemetry stays tailnet-public while
coordination reads (`require_coordination_reader`) fail closed with 401.
Surrounding whitespace on the token is ignored on both sides of the compare, and
a whitespace-only token is unset (#4850).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

os.environ.setdefault("DASHBOARD_API_KEY", "test-key")

from fastapi import HTTPException  # noqa: E402
from identity import Principal, require_coordination_reader, require_fleet_peer  # noqa: E402


def _request(*, session: dict | None = None) -> MagicMock:
    req = MagicMock()
    req.session = session if session is not None else {}
    return req


# ── No token configured → #4851 split: telemetry tailnet-public, coordination fail-closed ──


def test_no_token_configured_allows_anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4851 policy: unset fleet token keeps non-coordination telemetry tailnet-public."""
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_LOOPBACK_AUTH", raising=False)
    label = require_fleet_peer(_request(), header_token=None)
    assert label == "anonymous:tailnet"


def test_no_token_configured_coordination_reader_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4850/#4851: coordination reads are not tailnet-public telemetry; unset token → 401."""
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_LOOPBACK_AUTH", raising=False)
    with pytest.raises(HTTPException) as exc:
        require_coordination_reader(_request(), header_token=None, cookie_token=None)
    assert exc.value.status_code == 401


def test_no_token_configured_blank_bearer_never_authenticates_as_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Bearer ` with an empty token must never match as an authenticated fleet peer."""
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_LOOPBACK_AUTH", raising=False)
    label = require_fleet_peer(_request(), header_token="Bearer ", cookie_token=None)
    assert label != "fleet-peer"


def test_padded_fleet_token_authenticates_outgoing_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Peer probes send ``fleet_auth_headers()``; the gate must accept that header.

    A token with surrounding whitespace is stripped before it is placed on the
    wire. Comparing that header to the raw environment value returns 401 and
    the hub marks the peer pool offline.
    """
    monkeypatch.setenv("HUB_FLEET_TOKEN", "  the-fleet-token  ")  # pragma: allowlist secret
    from identity import require_orchestrator_peer, require_scope
    from proxy_utils import fleet_auth_headers

    headers = fleet_auth_headers()
    assert headers == {"Authorization": "Bearer the-fleet-token"}
    header = headers["Authorization"]
    assert require_fleet_peer(_request(), header_token=header, cookie_token=None) == "fleet-peer"
    assert require_coordination_reader(_request(), header_token=header, cookie_token=None) == "fleet-peer"
    assert require_orchestrator_peer(_request(), header_token=header) == "fleet-peer"

    req = _request()
    req.app.dependency_overrides = {}
    req.session = {}
    principal = require_scope("fleet.read")(req, header_token=header, cookie_token=None)
    assert principal.id == "fleet-peer"


def test_whitespace_only_fleet_token_is_treated_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """A whitespace-only token is unset: telemetry follows the unset split, and a
    blank bearer still cannot authenticate as a fleet peer."""
    monkeypatch.setenv("HUB_FLEET_TOKEN", "   ")
    monkeypatch.delenv("DASHBOARD_LOOPBACK_AUTH", raising=False)
    from proxy_utils import fleet_auth_headers

    assert fleet_auth_headers() == {}
    for header in (None, "Bearer ", "Bearer    "):
        assert require_fleet_peer(_request(), header_token=header, cookie_token=None) == "anonymous:tailnet"
        with pytest.raises(HTTPException) as exc:
            require_coordination_reader(_request(), header_token=header, cookie_token=None)
        assert exc.value.status_code == 401


def test_no_token_configured_accepts_authenticated_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    import identity

    prin = Principal(id="alice", type="human", name="Alice", roles=["operator"])
    monkeypatch.setitem(identity.identity_manager.principals, "alice", prin)
    monkeypatch.setattr(identity.sm, "touch_session", lambda sid: True)

    req = _request(session={"principal_id": "alice", "session_id": "sess1"})
    label = require_fleet_peer(req, header_token=None)
    assert label == "principal:alice"


def test_no_token_configured_accepts_enabled_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    req = _request()
    req.method = "GET"
    req.client = SimpleNamespace(host="127.0.0.1")
    label = require_fleet_peer(req, header_token=None, cookie_token=None)
    assert label == "principal:__loopback__"


# ── Token configured → unauthenticated caller rejected ───────────────────────


def test_token_configured_rejects_missing_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    with pytest.raises(HTTPException) as exc:
        require_fleet_peer(_request(), header_token=None)
    assert exc.value.status_code == 401


def test_token_configured_rejects_wrong_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    with pytest.raises(HTTPException) as exc:
        require_fleet_peer(_request(), header_token="Bearer wrong-token")
    assert exc.value.status_code == 401


def test_token_configured_coordination_reader_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a token set, an unauthenticated coordination read is rejected too."""
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    for header in (None, "Bearer ", "Bearer wrong-token"):
        with pytest.raises(HTTPException) as exc:
            require_coordination_reader(_request(), header_token=header, cookie_token=None)
        assert exc.value.status_code == 401


# ── Token configured → correct fleet token accepted ──────────────────────────


def test_token_configured_accepts_matching_fleet_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    label = require_fleet_peer(_request(), header_token="Bearer the-fleet-token")
    assert label == "fleet-peer"


# ── A valid principal is always accepted (even with token set) ───────────────


def test_valid_principal_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    import identity

    prin = Principal(id="alice", type="human", name="Alice", roles=["operator"])
    monkeypatch.setitem(identity.identity_manager.principals, "alice", prin)
    monkeypatch.setattr(identity.sm, "touch_session", lambda sid: True)

    req = _request(session={"principal_id": "alice", "session_id": "sess1"})
    label = require_fleet_peer(req, header_token=None)
    assert label == "principal:alice"


def test_valid_service_token_principal_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    import identity

    prin = Principal(id="bot", type="bot", name="Bot", roles=["bot"], scopes=["fleet.read"])
    monkeypatch.setattr(identity.identity_manager, "verify_token", lambda raw: prin if raw == "svc-tok" else None)

    label = require_fleet_peer(_request(), header_token="Bearer svc-tok")
    assert label == "principal:bot"


def test_principal_without_fleet_read_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    import identity

    prin = Principal(id="agent-codex", type="bot", name="Codex", roles=["bot"])
    monkeypatch.setattr(identity.identity_manager, "verify_token", lambda raw: prin if raw == "svc-tok" else None)

    with pytest.raises(HTTPException) as exc:
        require_fleet_peer(_request(), header_token="Bearer svc-tok")
    assert exc.value.status_code == 403
    assert exc.value.detail["required_scope"] == "fleet.read"


# ── Uses constant-time comparison (hmac.compare_digest) ──────────────────────


def test_uses_constant_time_comparison() -> None:
    """The implementation must use hmac.compare_digest, not == (timing-safe)."""
    src = (_BACKEND / "identity.py").read_text(encoding="utf-8")
    assert "hmac.compare_digest" in src, "fleet token comparison must use hmac.compare_digest (#922)"


# ── HTTP-level: the /api/fleet/status route is gated ─────────────────────────


def test_fleet_status_route_returns_401_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end: with HUB_FLEET_TOKEN set, GET /api/fleet/status without
    credentials returns 401."""
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    # Force local serving (not proxy) so the gate is what we exercise.
    monkeypatch.setenv("MACHINE_ROLE", "hub")

    import routers.fleet as fleet_mod
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret-key")  # pragma: allowlist secret
    app.include_router(fleet_mod.router)
    client = TestClient(app, raise_server_exceptions=False)

    resp = client.get("/api/fleet/status")
    assert resp.status_code == 401


def test_fleet_status_route_accepts_fleet_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_FLEET_TOKEN", "the-fleet-token")  # pragma: allowlist secret
    monkeypatch.setenv("MACHINE_ROLE", "hub")

    import routers.fleet as fleet_mod
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret-key")  # pragma: allowlist secret
    app.include_router(fleet_mod.router)
    client = TestClient(app, raise_server_exceptions=False)

    resp = client.get("/api/fleet/status", headers={"Authorization": "Bearer the-fleet-token"})
    # Not 401/403 — the auth gate passed (handler may still 5xx on gh calls in
    # this minimal harness, but the perimeter is what we assert).
    assert resp.status_code not in (401, 403)


def test_fleet_status_route_allows_anonymous_when_token_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4851 policy at the route level: unset HUB_FLEET_TOKEN keeps telemetry
    tailnet-public (not 401); single-node hubs keep answering peer fan-out."""
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_LOOPBACK_AUTH", raising=False)
    monkeypatch.setenv("MACHINE_ROLE", "hub")

    import routers.fleet as fleet_mod
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret-key")  # pragma: allowlist secret
    app.include_router(fleet_mod.router)
    client = TestClient(app, raise_server_exceptions=False)

    resp = client.get("/api/fleet/status")
    # The gate passed; the handler may still 5xx on gh calls in this minimal
    # harness, but it must not answer 401/403.
    assert resp.status_code not in (401, 403)
