"""Proxy utilities for hub-spoke topology."""

from __future__ import annotations

import logging
import os
import time

import dashboard_config
import httpx
from fastapi import HTTPException, Request

log = logging.getLogger("dashboard.proxy")

# Timeout for a proxied request to the hub (issue #1745). A node waiting
# longer than this for the hub's answer gets an httpx timeout, so any
# hub-side "wait then answer degraded" budget must stay below this value.
HUB_PROXY_TIMEOUT_S = 15.0
HEALTH_PROXY_HOP_HEADER = "x-dashboard-health-hop"

# ── Hub circuit breaker (issue: blank dashboard when the hub is offline) ──────
# A spoke proxies fleet-wide endpoints to HUB_URL. If the hub is unreachable the
# proxy used to raise 504/503 on EVERY request, so a dead hub blanked the whole
# dashboard. We now open a short-lived circuit breaker on a hub failure: while it
# is open, ``should_proxy_fleet_to_hub`` returns False so the node serves its OWN
# local data instead of hammering (and timing out on) a dead hub. A successful
# proxy closes the breaker immediately.
HUB_CIRCUIT_COOLDOWN_S = 30.0
_hub_unhealthy_until = 0.0  # monotonic-clock deadline; hub is "down" while now < this


def mark_hub_unreachable(cooldown_s: float = HUB_CIRCUIT_COOLDOWN_S) -> None:
    """Open the hub circuit breaker for ``cooldown_s`` seconds (hub is down)."""
    global _hub_unhealthy_until
    _hub_unhealthy_until = time.monotonic() + cooldown_s


def hub_in_cooldown() -> bool:
    """True while the hub circuit breaker is open (hub recently unreachable)."""
    is_open = time.monotonic() < _hub_unhealthy_until
    _record_hub_circuit_state(is_open)
    return is_open


def reset_hub_circuit() -> None:
    """Close the hub circuit breaker (called on a successful proxy / by tests)."""
    global _hub_unhealthy_until
    _hub_unhealthy_until = 0.0
    _record_hub_circuit_state(False)


def _record_hub_circuit_state(is_open: bool) -> None:
    try:
        from prometheus_metrics import set_hub_circuit_open  # noqa: PLC0415

        set_hub_circuit_open(is_open)
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        log.debug("Hub circuit metric update skipped: %s", exc)


# Headers that must NEVER be forwarded to the hub (issue #347).
# Forwarding these would allow credential laundering if HUB_URL is
# misconfigured to point at a host controlled by a different tenant.
_SENSITIVE_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "cookie",
        "x-api-key",
        "x-csrf-token",
    }
)

# Headers removed for technical reasons (hop-by-hop).
_HOP_BY_HOP_HEADERS: frozenset[str] = frozenset({"host", "content-length"})


def _translate_upstream_response(resp: httpx.Response, upstream_name: str, request_id: str = "") -> dict:
    if resp.status_code == 204:
        return {"status": "no_content"}
    if not resp.headers.get("content-type", "").startswith("application/json"):
        body_snippet = resp.content[:200].decode("utf-8", errors="replace") if hasattr(resp, "content") else ""
        log.warning(
            "[%s] %s returned non-JSON (%d). Body: %s", request_id, upstream_name, resp.status_code, body_snippet
        )
        raise HTTPException(status_code=502, detail=f"{upstream_name} returned non-JSON ({resp.status_code})")
    body = resp.json()
    if not 200 <= resp.status_code < 300:
        raise _upstream_error(resp.status_code, body, upstream_name, resp.headers.get("retry-after"))
    return body


# The upstream refused this machine's own fleet token (unknown, or lacking a scope).
# The caller's session is fine, so the caller must not be told it is unauthenticated
# or forbidden.
_UPSTREAM_REFUSED_THIS_MACHINE: frozenset[int] = frozenset({401, 403})


def _upstream_error(status: int, body: object, upstream_name: str, retry_after: str | None = None) -> HTTPException:
    """Map an upstream error answer to the error this machine's caller gets (#4417).

    Precondition: ``status`` is outside 2xx. An upstream error is never returned as a
    success body.
    - 401/403: 502 with a fixed message; the upstream body is not relayed.
    - other 4xx: same status, the upstream ``detail``, and its ``Retry-After`` header.
    - anything else: 502 with the upstream ``detail``.
    Only ``detail`` is relayed; other top-level fields of the upstream body are dropped.
    """
    if status in _UPSTREAM_REFUSED_THIS_MACHINE:
        log.warning("%s refused this machine's fleet token (HTTP %d)", upstream_name, status)
        return HTTPException(status_code=502, detail=f"{upstream_name} refused this machine's fleet token ({status})")
    detail = (body.get("detail") if isinstance(body, dict) else None) or f"{upstream_name} returned HTTP {status}"
    if 400 <= status < 500:
        headers = {"Retry-After": retry_after} if retry_after else None
        return HTTPException(status_code=status, detail=detail, headers=headers)
    return HTTPException(status_code=502, detail=detail)


def fleet_auth_headers() -> dict[str, str]:
    """Bearer header for intra-fleet calls; empty when HUB_FLEET_TOKEN is unset.

    Gated fleet routes enforce the trust boundary whenever a token is
    configured, so every direct fleet call (proxies and the hub's peer-status
    probes) must present the shared token (see docs/runbooks/hub-credentials.md).
    Surrounding whitespace is removed so the header matches the trimmed inbound
    ``require_fleet_peer`` compare; a whitespace-only value is unset (#4850).
    """
    token = os.environ.get("HUB_FLEET_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _safe_forward_headers(request: Request) -> dict[str, str]:
    """Return a header dict safe to forward to the hub.

    Strips all sensitive headers (Authorization, Cookie, X-API-Key,
    X-CSRF-Token) and hop-by-hop headers.  Injects the intra-fleet bearer
    token (HUB_FLEET_TOKEN) for hub authentication instead.
    """
    forwarded: dict[str, str] = {}
    for key, value in request.headers.items():
        lkey = key.lower()
        if lkey in _SENSITIVE_HEADERS or lkey in _HOP_BY_HOP_HEADERS:
            continue
        forwarded[key] = value

    # Inject intra-fleet bearer token (see docs/runbooks/hub-credentials.md).
    forwarded.update(fleet_auth_headers())

    return forwarded


async def proxy_to_hub(request: Request, *, require_success: bool = False):
    """Proxy request to the designated HUB_URL for hub-spoke topology.

    Sensitive caller headers are stripped and replaced with the intra-fleet
    bearer token so that operator credentials cannot be laundered to the hub
    (issue #347).

    Health callers opt into ``require_success``: a non-2xx response raises
    before resetting the circuit or accepting a healthy-shaped JSON body.
    Health probes stamp one fixed hop marker, replacing caller-provided values,
    so a misconfigured node-to-node or self URL cannot recurse.
    For every caller a non-2xx hub answer raises (see ``_upstream_error``, #4417);
    only a 2xx JSON body or a 204 is returned.
    """
    if not dashboard_config.HUB_URL:
        raise HTTPException(status_code=502, detail="HUB_URL not configured")
    async with httpx.AsyncClient(timeout=HUB_PROXY_TIMEOUT_S) as client:
        url = f"{dashboard_config.HUB_URL}{request.url.path}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        try:
            headers = _safe_forward_headers(request)
            if require_success and request.url.path == "/api/health":
                headers = {key: value for key, value in headers.items() if key.lower() != HEALTH_PROXY_HOP_HEADER}
                headers[HEALTH_PROXY_HOP_HEADER] = "1"
            req = client.build_request(
                request.method,
                url,
                headers=headers,
                content=await request.body(),
            )
            resp = await client.send(req)
            if require_success and not 200 <= resp.status_code < 300:
                raise HTTPException(status_code=502, detail=f"Hub returned HTTP {resp.status_code}")
            reset_hub_circuit()  # hub answered → close the breaker
            return _translate_upstream_response(resp, "Hub proxy")
        except httpx.TimeoutException as e:
            log.warning("Hub proxy timeout for %s: %s", request.url.path, e)
            mark_hub_unreachable()  # open breaker → serve local until it recovers
            raise HTTPException(status_code=504, detail="Hub timeout") from e
        except httpx.ConnectError as e:
            log.warning("Hub proxy connect error for %s: %s", request.url.path, e)
            mark_hub_unreachable()  # open breaker → serve local until it recovers
            raise HTTPException(status_code=503, detail="Hub connection error") from e
        except HTTPException:
            raise
        except Exception as e:
            log.warning("Hub proxy error for %s: %s", request.url.path, e)
            raise HTTPException(status_code=502, detail="Hub proxy error") from e


def request_prefers_local(request: Request) -> bool:
    """True when the caller asked for this machine only (``?local=1`` or ``?scope=local``)."""
    local_value = request.query_params.get("local", "").lower()
    scope_value = request.query_params.get("scope", "").lower()
    return local_value in {"1", "true", "yes", "local"} or scope_value == "local"


def should_mark_hub_circuit_degraded(request: Request) -> bool:
    """Return True when local data is served only because the hub circuit is open."""
    return (
        dashboard_config.MACHINE_ROLE == "node"
        and bool(dashboard_config.HUB_URL)
        and hub_in_cooldown()
        and not request_prefers_local(request)
    )


def should_proxy_fleet_to_hub(request: Request) -> bool:
    """Return True when this node should use the hub's fleet-wide view.

    When the hub circuit breaker is open (hub recently unreachable) we return
    False so the node serves its own local data instead of timing out on a dead
    hub — preventing a blank dashboard fleet-wide.
    """
    if dashboard_config.MACHINE_ROLE != "node" or not dashboard_config.HUB_URL or hub_in_cooldown():
        return False
    return not request_prefers_local(request)
