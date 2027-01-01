"""Failing-first contract tests for #5530: proxy identity headers never fall back to loopback auth.

Spec: band2-runner_dashboard-20261229-8244 (Runner_Dashboard#5530), threat matrix row
"Fallback Auth Bypass (LOOPBACK_AUTH=1 / DIRECT_ALLOW=1)": when ``Tailscale-User-Login``
or ``X-Forwarded-For`` is present and Tailscale verification fails, the request must
hard-deny (401) and never fall through to the dev-only ``DASHBOARD_LOOPBACK_AUTH=1``
loopback principal.

A request that carries Tailscale proxy identity headers is claiming to be proxied by
``tailscale serve``. If that claim could not be verified, downgrading it to the dev
loopback principal would let a spoofed or failed proxy assertion be rescued by the
very flag that grants operator-equivalent local privileges.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

_BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import identity as _identity  # noqa: E402
from identity import Principal, require_principal  # noqa: E402
from tailnet_identity import build_asgi_app  # noqa: E402

_LOOPBACK_PEER = ("127.0.0.1", 54321)
_LOGIN = "alice@example.com"
_PROXY_SECRET = "synthetic-proxy-secret-" + "x" * 24  # pragma: allowlist secret

_PROXY_HEADERS: tuple[dict[str, str], ...] = (
    {"Tailscale-User-Login": _LOGIN},
    {"x-forwarded-for": "127.0.0.1"},
    {"X-Forwarded-For": "127.0.0.1"},
    {"Tailscale-User-Login": _LOGIN, "X-Forwarded-For": "127.0.0.1"},
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DASHBOARD_TAILSCALE_AUTH",
        "DASHBOARD_TAILSCALE_LOGINS",
        "DASHBOARD_TAILSCALE_SELF_IPS",
        "DASHBOARD_TAILSCALE_WSL_WHOIS",
        "DASHBOARD_TAILSCALE_PROXY_SECRET",
        "DASHBOARD_TAILSCALE_DIRECT_ALLOW",
        "DASHBOARD_LOOPBACK_AUTH",
        "DASHBOARD_LOOPBACK_SESSION_FALLBACK",
        "DASHBOARD_LOOPBACK_OPERATOR_WRITES",
        "DASHBOARD_DEV_LOGIN",
        "HUB_FLEET_TOKEN",
        "WSL_DISTRO_NAME",
    ):
        monkeypatch.delenv(name, raising=False)


def _http_request(
    headers: dict[str, str] | None = None,
    *,
    method: str = "GET",
    path: str = "/whoami",
    client: tuple[str, int] = _LOOPBACK_PEER,
) -> Request:
    raw = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()]
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw,
        "client": client,
        "server": ("127.0.0.1", 8321),
        "session": {},
        "app": SimpleNamespace(dependency_overrides={}),
    }
    return Request(scope)


def _whoami_app() -> FastAPI:
    app = FastAPI()
    dep = Depends(require_principal)

    @app.get("/whoami")
    def whoami(principal: Principal = dep) -> dict[str, str]:
        return {"id": principal.id}

    return app


async def _whoami(headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    async with AsyncClient(
        transport=ASGITransport(app=build_asgi_app(_whoami_app()), client=_LOOPBACK_PEER),
        base_url="http://testserver",
    ) as ac:
        response = await ac.get("/whoami", headers=headers or {})
    return response.status_code, response.json()


# ---------------------------------------------------------------------------
# Full-stack: require_principal must hard-deny instead of granting __loopback__
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("headers", _PROXY_HEADERS)
async def test_forged_proxy_identity_headers_denied_despite_loopback_auth(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    status, body = await _whoami(headers)
    assert status == 401
    assert body.get("id") != "__loopback__"


async def test_plain_loopback_request_keeps_dev_loopback_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    status, body = await _whoami()
    assert status == 200
    assert body == {"id": "__loopback__"}


async def test_failed_relay_assertion_never_downgrades_to_loopback_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configured relay secret + forged assertion + loopback XFF: hard 401, not __loopback__."""
    for key, value in {
        "DASHBOARD_LOOPBACK_AUTH": "1",
        "DASHBOARD_TAILSCALE_AUTH": "1",
        "DASHBOARD_TAILSCALE_LOGINS": _LOGIN,
        "DASHBOARD_TAILSCALE_PROXY_SECRET": _PROXY_SECRET,
        "DASHBOARD_TAILSCALE_WSL_WHOIS": "1",
        "WSL_DISTRO_NAME": "Ubuntu-22.04",
    }.items():
        monkeypatch.setenv(key, value)
    status, body = await _whoami(
        {
            "Tailscale-User-Login": _LOGIN,
            "X-Forwarded-For": "127.0.0.1",
            "X-RD-Proxy-Ts": "1700000000",
            "X-RD-Proxy-Auth": "0" * 64,
        }
    )
    assert status == 401
    assert body.get("id") != "__loopback__"


# ---------------------------------------------------------------------------
# The shared predicate: Design-by-Contract on the loopback fallback seam
# ---------------------------------------------------------------------------


def test_loopback_fallback_allowed_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = _identity.loopback_fallback_allowed
    assert callable(allowed)
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    assert allowed(_http_request()) is True
    for headers in _PROXY_HEADERS:
        assert allowed(_http_request(headers=headers)) is False
    assert allowed(_http_request(client=("100.64.0.20", 5555))) is False

    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "true")
    assert allowed(_http_request()) is False
    monkeypatch.delenv("DASHBOARD_LOOPBACK_AUTH")
    assert allowed(_http_request()) is False


def test_loopback_fallback_allowed_tolerates_mock_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing unit-seam MagicMock requests (no real getlist) stay allowed."""
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    req = MagicMock()
    req.client.host = "127.0.0.1"
    req.headers.get.return_value = None
    assert _identity.loopback_fallback_allowed(req) is True


# ---------------------------------------------------------------------------
# Every DASHBOARD_LOOPBACK_AUTH grant site uses the same fail-closed predicate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("headers", _PROXY_HEADERS)
def test_require_principal_denies_loopback_with_proxy_headers(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    with pytest.raises(HTTPException) as exc_info:
        require_principal(request=_http_request(headers=headers), header_token=None, cookie_token=None)
    assert exc_info.value.status_code == 401


def test_require_principal_plain_loopback_still_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    prin = require_principal(request=_http_request(), header_token=None, cookie_token=None)
    assert prin.id == "__loopback__"


@pytest.mark.parametrize("headers", _PROXY_HEADERS)
def test_resolve_perimeter_principal_denies_loopback_with_proxy_headers(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    assert _identity.resolve_perimeter_principal(_http_request(headers=headers)) is None
    assert _identity.resolve_perimeter_principal(_http_request()) is not None


@pytest.mark.parametrize("headers", _PROXY_HEADERS)
def test_require_orchestrator_peer_denies_loopback_with_proxy_headers(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    with pytest.raises(HTTPException) as exc_info:
        _identity.require_orchestrator_peer(_http_request(headers=headers), header_token=None)
    assert exc_info.value.status_code == 401
    assert _identity.require_orchestrator_peer(_http_request(), header_token=None) == "loopback-dev"


@pytest.mark.parametrize("headers", _PROXY_HEADERS)
def test_loopback_fleet_reader_denies_proxy_headers(monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    assert _identity._loopback_fleet_reader(_http_request(headers=headers), None, None) is None
    assert _identity._loopback_fleet_reader(_http_request(), None, None) is not None


@pytest.mark.parametrize("factory", [_identity.require_scope, _identity.require_any_scope])
async def test_require_scope_checkers_deny_loopback_with_proxy_headers(
    monkeypatch: pytest.MonkeyPatch, factory: Any
) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    app = FastAPI()
    dep = Depends(factory("fleet.read"))

    @app.get("/scoped")
    def scoped(principal: Principal = dep) -> dict[str, str]:
        return {"id": principal.id}

    wrapped = build_asgi_app(app)
    async with AsyncClient(
        transport=ASGITransport(app=wrapped, client=_LOOPBACK_PEER),
        base_url="http://testserver",
    ) as ac:
        denied = await ac.get("/scoped", headers={"X-Forwarded-For": "127.0.0.1"})
        denied_login = await ac.get("/scoped", headers={"Tailscale-User-Login": _LOGIN})
        allowed = await ac.get("/scoped")
    assert denied.status_code == 401
    assert denied_login.status_code == 401
    assert allowed.status_code == 200
    assert allowed.json() == {"id": "__loopback__"}


@pytest.mark.parametrize("headers", _PROXY_HEADERS)
def test_coordination_writer_denies_loopback_with_proxy_headers(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    from coordination import auth as coord_auth

    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    monkeypatch.setenv("DASHBOARD_LOOPBACK_OPERATOR_WRITES", "1")
    with pytest.raises(HTTPException) as exc_info:
        coord_auth.require_coordination_writer(request=_http_request(headers=headers), header_token=None)
    assert exc_info.value.status_code == 401
    caller = coord_auth.require_coordination_writer(request=_http_request(), header_token=None)
    assert caller.label == "loopback-dev"


@pytest.mark.parametrize("headers", _PROXY_HEADERS)
def test_agent_bus_dependencies_deny_loopback_with_proxy_headers(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    from routers import agent_bus

    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    req = _http_request(headers=headers)
    with pytest.raises(HTTPException) as exc_info:
        agent_bus.require_agent_bus_principal(request=req, header_token=None)
    assert exc_info.value.status_code == 401
    with pytest.raises(HTTPException) as exc_info:
        agent_bus._fleet_or_writer(request=req, header_token=None)
    assert exc_info.value.status_code == 401

    plain = _http_request()
    assert agent_bus.require_agent_bus_principal(request=plain, header_token=None).id == "__loopback__"
    assert agent_bus._fleet_or_writer(request=plain, header_token=None)[0].id == "__loopback__"


@pytest.mark.parametrize("headers", _PROXY_HEADERS)
def test_library_peer_denies_loopback_with_proxy_headers(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    from routers import library

    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    monkeypatch.setenv("HUB_FLEET_TOKEN", "hub-token-for-loopback-contract-test")  # pragma: allowlist secret
    with pytest.raises(HTTPException) as exc_info:
        library.require_library_peer(request=_http_request(headers=headers), header_token=None, cookie_token=None)
    assert exc_info.value.status_code == 401
    prin = library.require_library_peer(request=_http_request(), header_token=None, cookie_token=None)
    assert prin.id == "__loopback__"


async def test_oauth_login_redirect_denies_loopback_with_proxy_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    from routers import auth as auth_routes

    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    monkeypatch.setenv("DASHBOARD_LOOPBACK_SESSION_FALLBACK", "1")
    monkeypatch.setattr(
        auth_routes, "_oauth_config_for_request", lambda _request: SimpleNamespace(diagnostic=lambda: {"ready": False})
    )
    monkeypatch.setattr(auth_routes, "external_browser_request", lambda _request: False)

    def _not_ready(_config: Any) -> None:
        raise HTTPException(status_code=503, detail="Production GitHub OAuth is not ready.")

    monkeypatch.setattr(auth_routes, "_require_production_oauth", _not_ready)

    with pytest.raises(HTTPException) as exc_info:
        await auth_routes.github_login(_http_request(path="/api/auth/github", headers={"X-Forwarded-For": "127.0.0.1"}))
    assert exc_info.value.status_code == 503

    response = await auth_routes.github_login(_http_request(path="/api/auth/github"))
    assert response.status_code == 307
    assert response.headers["location"] == "/"
