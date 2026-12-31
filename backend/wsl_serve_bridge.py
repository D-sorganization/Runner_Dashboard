"""Optional mTLS listener for traffic verified before WSL NAT (#5620)."""

from __future__ import annotations

import asyncio
import os
import ssl
from pathlib import Path

import tailnet_identity as identity
import uvicorn
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


def _serve_ip(headers: Headers) -> str | None:
    addresses = headers.getlist("x-forwarded-for")
    logins = headers.getlist("tailscale-user-login")
    if (
        len(addresses) != 1
        or "%" in addresses[0]
        or not identity._is_tailnet_addr(addresses[0])
        or len(logins) != 1
        or logins[0].strip().lower() not in identity._allowed_logins()
        or headers.getlist("x-forwarded-proto") != ["https"]
        or "tailscale-funnel-request" in headers
    ):
        return None
    return addresses[0]


def _authenticated(app: ASGIApp) -> ASGIApp:
    async def handle(scope: Scope, receive: Receive, send: Send) -> None:
        host = _serve_ip(Headers(scope=scope))
        client = scope.get("client")
        if host and scope.get("scheme") in ("https", "wss") and client and client[0] == "127.0.0.1":
            scope["client"] = (host, 0)
            who = await asyncio.to_thread(identity._tailscaled_whois_windows_cli, host, None)
            if who is not None:
                scope["rd.serve_whois"] = who
                if identity.tailnet_principal(HTTPConnection(scope)) is not None:
                    await app(scope, receive, send)
                    return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            await JSONResponse({"error": "Authentication required"}, status_code=401)(scope, receive, send)

    return identity.TransportPeerMiddleware(handle)


async def start_bridge(app: ASGIApp, *, port: int = 8323) -> uvicorn.Server | None:
    """Share the running app and event loop, without a second application lifespan."""
    directory = os.getenv("DASHBOARD_WSL_BRIDGE_DIR")
    if not directory:
        return None
    if not (
        identity._tailscale_auth_enabled() and identity._wsl_windows_whois_enabled() and identity._running_in_wsl()
    ):
        raise RuntimeError("The Serve bridge requires WSL and Windows Tailscale authentication")
    folder = Path(directory)
    if not folder.is_absolute():
        raise ValueError("DASHBOARD_WSL_BRIDGE_DIR must be absolute")
    config = uvicorn.Config(
        _authenticated(app),
        host="127.0.0.1",
        port=port,
        lifespan="off",
        proxy_headers=False,
        ssl_certfile=str(folder / "wsl.crt"),
        ssl_keyfile=str(folder / "wsl.key"),
        ssl_cert_reqs=ssl.CERT_REQUIRED,
        ssl_ca_certs=str(folder / "windows.crt"),
        log_config=None,
        access_log=False,
        limit_concurrency=64,
        timeout_graceful_shutdown=2,
    )
    config.load()
    server = uvicorn.Server(config)
    server.lifespan = config.lifespan_class(config)
    await server.startup()
    return server
