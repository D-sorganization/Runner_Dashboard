"""Health check endpoints for the runner dashboard.

Extracted from server.py as part of issue #159 god-module-refactor-2026q2.

Issue #332 — split /livez (no I/O) from /readyz (dependency checks).

/livez  — liveness probe. Returns 200 unconditionally if the process is up.
          No I/O, no dependency checks.  Suitable for systemd WatchdogSec /
          Kubernetes liveness probe.

/readyz — readiness probe. Runs a set of lightweight dependency probes
          (GitHub auth presence, gh CLI in PATH, SQLite stores readable).
          Returns 200 only when all probes pass; 503 otherwise with a
          structured ``{ status, checks }`` body.

/api/health — human-readable composite view (backward compat).  Retains the
              previous behaviour of checking GitHub API reachability and
              returning uptime/runner counts.
"""

from __future__ import annotations

import datetime as _dt_mod
import logging
import time

import dashboard_config
from cache_utils import cache_size
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from oauth_config import OAuthConfig
from prometheus_metrics import record_dashboard_health
from proxy_utils import (
    HEALTH_PROXY_HOP_HEADER,
    hub_in_cooldown,
    proxy_to_hub,
    should_mark_hub_circuit_degraded,
    should_proxy_fleet_to_hub,
)
from readiness import aggregate, get_default_probes

router = APIRouter(tags=["health"])
log = logging.getLogger("dashboard.health")


def _log_github_probe_failure(stage: str, exc: Exception) -> None:
    """Log only bounded probe metadata; exception content may contain secrets."""
    allowed_stages = {"local_probe", "hub_proxy", "hub_summary"}
    safe_stage = stage if stage in allowed_stages else "unknown"
    known_types = {"HTTPException", "RuntimeError", "TimeoutError", "ConnectionError", "ValueError"}
    error_type = type(exc).__name__
    safe_type = error_type if error_type in known_types else "OtherError"
    log.warning("github_health_probe_failed stage=%s error_type=%s", safe_stage, safe_type)


UTC = getattr(_dt_mod, "UTC", _dt_mod.timezone.utc)  # noqa: UP017


def _oauth_health_payload() -> dict:
    """OAuth readiness plus redacted operator token expiry (#2075)."""
    from github_app_user_oauth import aggregate_operator_auth_health  # noqa: PLC0415
    from identity import token_store_health_snapshot  # noqa: PLC0415

    payload: dict = dict(OAuthConfig.from_env().diagnostic())
    payload["operator_sessions"] = aggregate_operator_auth_health()
    payload["identity_tokens"] = token_store_health_snapshot()
    return payload


# ---------------------------------------------------------------------------
# /livez — liveness probe (NO I/O, always 200 if process is alive)
# ---------------------------------------------------------------------------


@router.get("/livez", tags=["diagnostics"])
async def livez() -> dict:
    """Liveness probe.

    Returns 200 with ``{"status": "ok"}`` unconditionally as long as the
    Python process is running and able to handle requests.  Performs no I/O
    and checks no external dependencies.

    Use this as the liveness target for systemd ``WatchdogSec`` or a
    Kubernetes liveness probe.  If this endpoint starts failing, the process
    is likely deadlocked or OOM-killed — not merely waiting for a dependency.
    """
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# /readyz — readiness probe (dependency checks, may return 503)
# ---------------------------------------------------------------------------


@router.get("/readyz", tags=["diagnostics"])
async def readyz() -> JSONResponse:
    """Readiness probe.

    Runs lightweight checks for each required dependency:
    - ``github_token`` — GitHub App auth or ``GH_TOKEN`` env var is present
    - ``gh_cli``       — ``gh`` binary is in PATH
    - ``lease_db``     — replay/lease SQLite store is readable
    - ``push_db``      — push-subscription SQLite store is readable

    Returns 200 when all checks pass.  Returns 503 with a structured body:
    ``{ "status": "down"|"degraded", "checks": { <name>: <status>|{status, detail} } }``
    when any check fails.

    Also includes ``session_secret_source`` for backward compatibility with
    existing monitoring scripts that key on that field.
    """
    assert dashboard_config.SESSION_SECRET_SOURCE in {
        "env",
        "persisted",
        "generated",
    }, f"unexpected SESSION_SECRET_SOURCE: {dashboard_config.SESSION_SECRET_SOURCE!r}"

    http_status, body = await aggregate(get_default_probes())
    body["session_secret_source"] = dashboard_config.SESSION_SECRET_SOURCE
    body["timestamp"] = _dt_mod.datetime.now(UTC).isoformat()
    return JSONResponse(content=body, status_code=http_status)


# ---------------------------------------------------------------------------
# /api/health — human-readable composite (backward compat, retains I/O)
# ---------------------------------------------------------------------------


async def _health_impl(github_health: dict | None = None, *, started_at: float | None = None) -> dict:
    """Build local health, optionally using a validated hub GitHub summary.

    Internal callers retain a direct local probe. Only GitHub fields are taken
    from the supplied summary; node identity and deployment remain local.
    """
    start = time.perf_counter() if started_at is None else started_at
    # Lazy import to avoid circular dependency with server.py
    from runner_inventory import fetch_org_runners  # noqa: PLC0415
    from server import (  # noqa: PLC0415
        BOOT_TIME,
        HOSTNAME,
        ORG,
        _cache_get,
        _cache_set,
        _deployment_info,
        gh_api_admin,
    )

    github_error_type = None
    github_auth = {"auth_source": "unknown", "status": "unknown"}
    try:
        import gh_client  # noqa: PLC0415

        if github_health is not None:
            gh_ok = github_health["github_api"] == "connected"
            runner_count = github_health["runners_registered"]
            github_error_type = github_health.get("github_error_type")
            github_auth = {
                "auth_source": github_health.get("github_auth_source", "unknown"),
                "status": github_health.get("github_auth_status", "unknown"),
            }
        else:
            github_auth = gh_client.get_status()
            # Reuse the runner cache so health checks don't add extra API calls.
            data = _cache_get("runners", 25.0)
            if data is None:
                data = await fetch_org_runners(gh_api_admin, ORG)
                _cache_set("runners", data)
                github_auth = gh_client.get_status()
            gh_ok = True
            runner_count = len(data.get("runners", []))
    except Exception as e:  # noqa: BLE001
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        github_error_type = type(e).__name__
        _log_github_probe_failure("local_probe", e)
        gh_ok = False
        runner_count = 0

    github_api = "connected" if gh_ok else "unreachable"
    from runner_control_health import get_runner_control_health  # noqa: PLC0415

    runner_control = get_runner_control_health()
    status = "healthy" if gh_ok and runner_control["status"] == "healthy" else "degraded"
    duration_s = time.perf_counter() - start
    record_dashboard_health(status, github_api, duration_s)
    hub_circuit_open = hub_in_cooldown()

    try:
        from staff.availability import get_availability_metrics  # noqa: PLC0415

        staff_avail = get_availability_metrics().to_dict()
    except Exception:  # noqa: BLE001
        staff_avail = {}

    from agent_principals_drift import agent_principals_config_drift  # noqa: PLC0415
    from machine_registry import machine_registry_is_empty  # noqa: PLC0415
    from serving_sha import hub_serving_status  # noqa: PLC0415

    deployment = _deployment_info()
    serving = hub_serving_status(deployed_sha=str(deployment.get("git_sha") or "unknown"))
    return {
        "status": status,
        "timestamp": _dt_mod.datetime.now(UTC).isoformat(),
        "hostname": HOSTNAME,
        "github_api": github_api,
        "github_error_type": github_error_type,
        "github_auth_source": github_auth.get("auth_source", "unknown"),
        "github_auth_status": github_auth.get("status", "unknown"),
        "runner_control": runner_control,
        "github_check_seconds": round(duration_s, 3),
        "hub_circuit_open": hub_circuit_open,
        "runners_registered": runner_count,
        "dashboard_uptime_seconds": int(time.time() - BOOT_TIME),
        "deployment": deployment,
        "serving_sha": serving["serving_sha"],
        "origin_main_sha": serving["origin_main_sha"],
        "serving_matches_origin_main": serving["serving_matches_origin_main"],
        "oauth": _oauth_health_payload(),
        "staff_availability": staff_avail,
        "machine_registry_empty": machine_registry_is_empty(),
        "agent_principals_config_drift": agent_principals_config_drift(),
    }


@router.get("/api/health", response_model=None)
async def health_check(request: Request) -> dict:
    """Use the configured hub's GitHub probe without replacing local identity.

    A hub failure or invalid summary is degraded, never a privileged local
    retry. Explicit local reads and standalone nodes keep the direct probe.
    """
    started_at = time.perf_counter()
    github_health = None
    forwarded_spoke = (
        dashboard_config.MACHINE_ROLE == "node"
        and bool(dashboard_config.HUB_URL)
        and HEALTH_PROXY_HOP_HEADER in request.headers
    )
    if forwarded_spoke or should_proxy_fleet_to_hub(request) or should_mark_hub_circuit_degraded(request):
        probe_stage = "hub_proxy"
        try:
            if forwarded_spoke:
                raise HTTPException(status_code=503, detail="Health proxy hop exceeded")
            if should_mark_hub_circuit_degraded(request):
                raise HTTPException(status_code=503, detail="Hub circuit open")
            summary = await proxy_to_hub(request, require_success=True)
            probe_stage = "hub_summary"
            github_health = _validate_hub_github_health(summary)
        except (HTTPException, ValueError) as exc:
            _log_github_probe_failure(probe_stage, exc)
            github_health = {
                "github_api": "unreachable",
                "runners_registered": 0,
                "github_error_type": type(exc).__name__,
            }
    return await _health_impl(github_health, started_at=started_at)


def _validate_hub_github_health(summary: object) -> dict:
    """Require a consistent connectivity state and nonnegative integer count."""
    if not isinstance(summary, dict):
        raise ValueError("Hub health must be an object")
    state = (summary.get("status"), summary.get("github_api"))
    count = summary.get("runners_registered")
    if state not in (("healthy", "connected"), ("degraded", "unreachable")):
        raise ValueError("Hub health has invalid connectivity state")
    if type(count) is not int or count < 0:
        raise ValueError("Hub runner count must be a nonnegative integer")
    for field in ("github_auth_source", "github_auth_status"):
        if field in summary and not isinstance(summary[field], str):
            raise ValueError(f"Hub {field} must be a string")
    if summary.get("github_error_type") is not None and not isinstance(summary["github_error_type"], str):
        raise ValueError("Hub GitHub error type must be a string or null")
    return summary


@router.get("/api/version")
async def api_version() -> dict:
    """Return dashboard and dispatch-envelope version compatibilities."""
    from dispatch_contract import (  # noqa: PLC0415
        MAX_ENVELOPE_VERSION,
        MIN_ENVELOPE_VERSION,
        SUPPORTED_SCHEMA_VERSIONS,
    )
    from server import _deployment_info  # noqa: PLC0415

    dep = _deployment_info()
    return {
        "dashboard": dep.get("version", "unknown"),
        "envelope": {
            "min": MIN_ENVELOPE_VERSION,
            "max": MAX_ENVELOPE_VERSION,
            "supported": sorted(list(SUPPORTED_SCHEMA_VERSIONS)),
        },
        "git_sha": dep.get("git_sha", "unknown"),
        "build_time": dep.get("build_time", "unknown"),
    }


@router.get("/health", tags=["diagnostics"])
async def launcher_health_check() -> dict:
    """Minimal health check for launcher recovery detection.

    Returns 200 if backend is ready. Used by PWA recovery modal for
    polling before triggering custom URL protocol.
    """
    return {
        "status": "ready",
        "timestamp": _dt_mod.datetime.now(UTC).isoformat(),
    }


@router.get("/api/cache/size", tags=["diagnostics"])
async def get_cache_size() -> dict:
    """Return current entry count for each bounded cache.

    Exposes the ``dashboard_cache_entries{cache}`` gauge so operators and
    monitoring scripts can track memory growth without a Prometheus scrape.
    Response shape: ``{"gauges": {"dashboard_cache_entries": {<cache>: <count>}}}``.
    """
    sizes = cache_size()
    return {
        "gauges": {
            "dashboard_cache_entries": sizes,
        },
        "max_sizes": {
            "main": dashboard_config.MAX_CACHE_SIZE,
        },
    }
