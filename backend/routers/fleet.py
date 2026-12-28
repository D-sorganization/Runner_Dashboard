"""Fleet management routes."""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import os
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any

import host_metric_history
import httpx
from dashboard_config import (
    DEPLOYMENT_FILE,
    FLEET_NODES,
    HOSTNAME,
    MACHINE_ROLE,
    ORG,
    VERSION,
    HttpTimeout,
    runner_limit,
)
from fastapi import APIRouter, Depends, Request, Response
from fleet_autoconfig import (
    _local_dashboard_url_candidates,
    derive_fleet_nodes_from_registry,
    derive_pool_topology,
)  # issue #942, #1169 — registry-driven pool topology & federation
from fleet_backup_drill import emit_restore_drill_failure_alert
from fleet_backup_pilot_status import read_fleet_backup_pilot_status
from fleet_events import (  # issue #863 — record runner/disk transitions
    FleetEventPoller,
    nodes_from_fleet_status,
)
from fleet_status_cache import fleet_status_cache_key, serve_fleet_status
from gh_utils import gh_api_admin
from identity import require_fleet_peer  # issue #922 — intra-fleet auth gate
from machine_registry import load_machine_registry
from node_auto_deploy_status import read_auto_deploy_fleet_status
from peer_probe import read_peer
from proxy_utils import (
    fleet_auth_headers,
    proxy_to_hub,
    should_mark_hub_circuit_degraded,
    should_proxy_fleet_to_hub,
)
from pydantic import BaseModel, Field
from routers.runners import run_runner_svc, runner_num_from_id, runner_svc_path
from routers.system import local_system_metrics_snapshot
from runner_inventory import fetch_org_runners
from system_utils import (
    classify_node_offline,
    get_deployment_info,
    resource_offline_reason,
)
from time_utils import now_ms, parse_github_ts, utc_now_iso

log = logging.getLogger("dashboard.fleet")
router = APIRouter(tags=["fleet"])

# Process-wide poller: diffs successive fleet snapshots into recorded events for
# the event-log feed (GET /api/events). Stateful (holds the previous snapshot),
# so it lives at module scope alongside the router.
_event_poller = FleetEventPoller()


def _record_fleet_events(responses: dict) -> None:
    """Feed the latest fleet snapshot into the event poller (best-effort).

    Never raises into the request path — event recording is observability, not
    a hard dependency of fleet status (Orthogonality).
    """
    try:
        nodes = nodes_from_fleet_status(responses)
        online_count = sum(1 for n in nodes if n.online)
        _event_poller.observe(
            nodes,
            ts=now_ms(),
            capacity=len(nodes) or None,
            online_count=online_count,
        )
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("Fleet event recording skipped: %s", exc)


async def _fleet_control_local(action: str) -> dict:
    """Scale runners on this machine only."""
    data = await fetch_org_runners(gh_api_admin, ORG)
    runners = data.get("runners", [])
    results = []

    log.info("Local runner control on %s: %s", HOSTNAME, action)

    if action == "all-up":
        for i in range(1, runner_limit() + 1):
            if runner_svc_path(i).exists():
                code, _, _ = await run_runner_svc(i, "start")
                results.append({"runner": i, "action": "start", "success": code == 0})

    elif action == "all-down":
        for i in range(1, runner_limit() + 1):
            if runner_svc_path(i).exists():
                code, _, _ = await run_runner_svc(i, "stop")
                results.append({"runner": i, "action": "stop", "success": code == 0})

    elif action == "up":
        online_nums = set()
        for r in runners:
            if r["status"] == "online":
                num = runner_num_from_id(r["id"], runners)
                if num:
                    online_nums.add(num)
        for i in range(1, runner_limit() + 1):
            if i not in online_nums:
                if runner_svc_path(i).exists():
                    code, _, _ = await run_runner_svc(i, "start")
                    results.append({"runner": i, "action": "start", "success": code == 0})
                    break

    elif action == "down":
        idle_runners = []
        for r in runners:
            if r["status"] == "online" and not r.get("busy"):
                num = runner_num_from_id(r["id"], runners)
                if num:
                    idle_runners.append(num)
        if idle_runners:
            target = max(idle_runners)
            if runner_svc_path(target).exists():
                code, _, _ = await run_runner_svc(target, "stop")
                results.append({"runner": target, "action": "stop", "success": code == 0})

    return {"results": results, "hostname": HOSTNAME}


# Runner control routes are defined in routers/runners.py


# Last-known-good metrics per fleet host, so a peer probe timeout keeps the
# numbers it last reported instead of answering with an empty offline stub
# (#5374). Bounded by ``MAX_PEER_LAST_KNOWN_AGE_S``; a row kept from beyond the
# window is dropped, so a long-dead host reads absent rather than stale-healthy.
def _parse_peer_last_known_age_s(raw: str | None, default: float = 600.0) -> float:
    """Parse ``RUNNER_DASHBOARD_PEER_LAST_KNOWN_S``, failing back to ``default``.

    Blank, invalid, non-finite, or negative values return ``default`` so a bad
    env override cannot block backend import or disable expiry.
    """
    text = (raw or "").strip()
    if not text:
        return default
    try:
        value = float(text)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value < 0.0:
        return default
    return value


MAX_PEER_LAST_KNOWN_AGE_S = _parse_peer_last_known_age_s(os.environ.get("RUNNER_DASHBOARD_PEER_LAST_KNOWN_S"))
_LAST_GOOD_PEER_METRICS: dict[str, dict[str, Any]] = {}


def _record_peer_success(peer_pool_name: str, updates: dict[str, Any]) -> None:
    """Remember each healthy host row a peer pool just reported.

    Preconditions: ``updates`` maps host name to that host's metrics payload.
    Postconditions: offline or stale rows are ignored so they never overwrite
    cached healthy metrics; stored rows preserve the host's own sample time
    when present so replayed offline rows never falsify freshness.
    """
    from fleet_status_cache import format_sampled_at, host_sampled_at

    fallback_sampled_at = utc_now_iso()
    for name, metrics in updates.items():
        if not isinstance(metrics, dict):
            continue
        if metrics.get("status") == "offline" or metrics.get("offline_reason") or metrics.get("metrics_stale") is True:
            continue
        host_ts = host_sampled_at(metrics)
        sampled_at = format_sampled_at(host_ts) if host_ts is not None else fallback_sampled_at
        _LAST_GOOD_PEER_METRICS[str(name)] = {
            "metrics": copy.deepcopy(metrics),
            "sampled_at": sampled_at,
            "pool": peer_pool_name,
        }


def _last_known_peer_rows(peer_pool_name: str) -> dict[str, dict[str, Any]]:
    """Return the rows a peer pool reported within ``MAX_PEER_LAST_KNOWN_AGE_S``.

    Postconditions: returns ``{}`` when the pool never answered or every stored
    row is older than the window; otherwise each row is a copy, so a caller's
    mutation cannot corrupt the remembered metrics.
    """
    moment = datetime.now(UTC)
    rows: dict[str, dict[str, Any]] = {}
    for name, record in _LAST_GOOD_PEER_METRICS.items():
        if not isinstance(record, dict) or record.get("pool") != peer_pool_name:
            continue
        metrics = record.get("metrics")
        try:
            sampled = parse_github_ts(record.get("sampled_at"))
        except (TypeError, ValueError):
            continue
        if not isinstance(metrics, dict) or sampled is None or sampled.tzinfo is None:
            continue
        if (moment - sampled).total_seconds() > MAX_PEER_LAST_KNOWN_AGE_S:
            continue
        rows[name] = copy.deepcopy(metrics)
    return rows


def _offline_peer_rows(peer_pool_name: str, reason: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Rows for a failed peer probe.

    Preconditions: ``reason`` is a ``classify_node_offline`` result. Postconditions:
    every row reads ``status``/``offline``; when the pool reported recently the row
    keeps those metrics flagged ``metrics_stale`` with their sample time, otherwise
    the pool gets the bare offline stub.
    """
    stub: dict[str, Any] = {
        "status": "offline",
        "error": reason["offline_detail"],
        **reason,
    }
    last_known = _last_known_peer_rows(peer_pool_name)
    if not last_known:
        return {peer_pool_name: stub}
    rows: dict[str, dict[str, Any]] = {}
    for name, metrics in last_known.items():
        record = _LAST_GOOD_PEER_METRICS[name]
        rows[name] = {**metrics, **stub, "metrics_stale": True, "_sampled_at": record["sampled_at"]}
    return rows


def _node_probe_timeout() -> httpx.Timeout:
    """Bounded HTTP timeout for cross-node fleet probes (#2110).

    Fleet status fans out concurrently; each peer gets a ~2 s read budget and
    a 1 s connect cap so one offline host cannot dominate hub latency.
    """
    return httpx.Timeout(
        HttpTimeout.FLEET_NODE_PROBE_READ_S,
        connect=HttpTimeout.FLEET_NODE_PROBE_CONNECT_S,
    )


async def _fetch_peer_pool(peer: dict, *, local_dashboard_urls: frozenset[str]) -> dict[str, dict]:
    """Fetch one peer pool's fleet status, classifying it offline on failure.

    Returns a ``{node_name: metrics}`` mapping to merge into the aggregate
    response. Independent per peer (no shared state) so callers can ``gather``
    them concurrently; an unreachable peer resolves to a single offline entry
    rather than raising.
    """
    peer_pool_name = peer["name"]
    peer_base = str(peer["url"]).strip().rstrip("/").lower()
    # Co-located pools on the same host must not recurse into our own
    # ``/api/fleet/status`` over loopback: with a single uvicorn worker that
    # deadlocks until the client times out (~30s).
    if peer_base in local_dashboard_urls:
        peer_url = f"{peer['url'].rstrip('/')}/api/system"
        single_key = True
    else:
        peer_url = f"{peer['url'].rstrip('/')}/api/fleet/status?exclude_pools=true"
        single_key = False
    try:
        async with httpx.AsyncClient() as client:
            headers = fleet_auth_headers()
            resp = await read_peer(lambda: client.get(peer_url, timeout=_node_probe_timeout(), headers=headers))
            if resp.status_code == 200:
                payload = resp.json()
                if single_key and isinstance(payload, dict):
                    updates = {peer_pool_name: payload}
                else:
                    updates = (
                        {k: v for k, v in payload.items() if not str(k).startswith("_")}
                        if isinstance(payload, dict)
                        else {}
                    )
                _record_peer_success(peer_pool_name, updates)
                return updates
            return _offline_peer_rows(peer_pool_name, classify_node_offline(status_code=resp.status_code))
    except Exception as e:  # noqa: BLE001 — any failure means the peer is offline
        log.warning("Failed to query peer pool %s at %s: %s", peer_pool_name, peer_url, e)
        return _offline_peer_rows(peer_pool_name, classify_node_offline(e))


# Hub receipt time for direct metrics, independent of peer clocks and cache age.
# Keep one endpoint per node so replacing a machine cannot inherit its history.
_LAST_NODE_SUCCESS: dict[str, tuple[str, str, dict[str, Any]]] = {}


async def _read_node_status(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
    """Keep a reachable dashboard online without treating health as fresh capacity."""

    async def metrics() -> dict[str, Any]:
        resp = await client.get(f"{url}/api/system", timeout=_node_probe_timeout())
        if resp.status_code != 200:
            reason = classify_node_offline(status_code=resp.status_code)
            return {"status": "offline", "error": reason["offline_detail"], **reason}
        data: dict[str, Any] = resp.json()
        data["_role"] = "node"
        return data

    async def liveness() -> dict[str, Any] | None:
        # Composite /api/health can proxy back to this hub or wait on GitHub.
        # /livez proves only that the peer can still serve requests.
        resp = await client.get(f"{url}/livez", timeout=_node_probe_timeout())
        if resp.status_code != 200:
            return None
        health = resp.json()
        if not isinstance(health, dict) or health.get("status") != "ok":
            return None
        return {"_role": "node", "status": "online", "dashboard_reachable": True, "metrics_stale": True}

    return await read_peer(metrics, fallback=liveness)


async def _collect_fleet_status(*, exclude_pools: bool) -> dict[str, Any]:
    """Build the fleet status aggregate (uncached)."""
    import os

    from dashboard_config import PORT, RUNNER_ALIASES

    responses: dict[str, Any] = {}

    registry = load_machine_registry()
    local_pool_name, peer_pools = derive_pool_topology(
        registry,
        local_port=PORT,
        display_name=HOSTNAME,
        platform_node="",
        runner_aliases=RUNNER_ALIASES,
    )
    local_dashboard_urls = frozenset(
        _local_dashboard_url_candidates(
            registry,
            display_name=HOSTNAME,
            platform_node="",
            runner_aliases=RUNNER_ALIASES,
            local_port=PORT,
        )
    )

    nodes_to_query = dict(FLEET_NODES)
    if not nodes_to_query and os.environ.get("AUTODERIVE_FLEET_NODES", "1").lower() not in {"0", "false", "no", ""}:
        nodes_to_query = derive_fleet_nodes_from_registry(
            registry,
            display_name=HOSTNAME,
            platform_node="",
            runner_aliases=RUNNER_ALIASES,
        )

    async def fetch_node(name: str, url: str) -> tuple[str, dict[str, Any]]:
        try:
            async with httpx.AsyncClient() as client:
                data = await _read_node_status(client, url)
            if data.get("status") != "offline" and not data.get("metrics_stale"):
                pressure = resource_offline_reason(data) or {}
                data.update(pressure)
                _LAST_NODE_SUCCESS[name] = (url, utc_now_iso(), pressure)
        except Exception as e:
            reason = classify_node_offline(e)
            data = {"status": "offline", "error": reason["offline_detail"], **reason}
        previous = _LAST_NODE_SUCCESS.get(name)
        if previous and previous[0] == url and data.get("metrics_stale"):
            data.update(previous[2])  # Liveness alone cannot clear a scheduling restriction.
        data["last_success_at"] = previous[1] if previous and previous[0] == url else None
        return name, data

    tasks: list[Awaitable[Any]] = [local_system_metrics_snapshot()]
    node_items = list(nodes_to_query.items()) if not exclude_pools else []
    tasks.extend(fetch_node(name, url) for name, url in node_items)
    peer_list = peer_pools if not exclude_pools else []
    tasks.extend(_fetch_peer_pool(peer, local_dashboard_urls=local_dashboard_urls) for peer in peer_list)

    gathered = await asyncio.gather(*tasks)
    local_metrics = gathered[0]
    from runner_control_health import get_runner_control_health  # noqa: PLC0415

    local_metrics["runner_control"] = get_runner_control_health()
    local_metrics["deployment"] = get_deployment_info(VERSION, DEPLOYMENT_FILE)
    local_metrics["auto_deploy"] = read_auto_deploy_fleet_status()
    local_metrics["fleet_backup_pilot"] = read_fleet_backup_pilot_status()
    local_metrics["_role"] = "hub" if MACHINE_ROLE == "hub" else "node"
    local_res_reason = resource_offline_reason(local_metrics)
    if local_res_reason:
        local_metrics.update(local_res_reason)
    responses[local_pool_name or HOSTNAME] = local_metrics

    node_results = gathered[1 : 1 + len(node_items)]
    for item in node_results:
        name, data = item
        responses[name] = data

    peer_results = gathered[1 + len(node_items) :]
    for updates in peer_results:
        responses.update(updates)

    _record_fleet_events(responses)
    await asyncio.to_thread(host_metric_history.record_fleet_status, responses)
    return responses


@router.get("/api/fleet/status", dependencies=[Depends(require_fleet_peer)])
async def get_fleet_status(request: Request, response: Response, exclude_pools: bool = False):
    """Get full system metrics state for all machines in the fleet network.

    Gated by require_fleet_peer (#922): when HUB_FLEET_TOKEN is set on this node,
    callers must present a valid principal or the fleet bearer token; otherwise
    (no token configured) fleet reads remain tailnet-public.
    """
    if not exclude_pools and should_proxy_fleet_to_hub(request):
        return await proxy_to_hub(request)
    degraded_by_hub_circuit = should_mark_hub_circuit_degraded(request)

    cache_key = fleet_status_cache_key(exclude_pools=exclude_pools)

    async def collect() -> dict[str, Any]:
        return await _collect_fleet_status(exclude_pools=exclude_pools)

    responses = await serve_fleet_status(cache_key, collect)
    if degraded_by_hub_circuit:
        responses = {**responses, "_degraded": True}
        response.headers["X-Dashboard-Degraded"] = "hub-circuit-open"
    try:
        from email_intake.health import email_intake_status

        responses["_email_intake"] = email_intake_status()
    except Exception as exc:  # pragma: no cover - observability only
        log.debug("email intake status skipped: %s", exc)
    return responses


class HostHistoryResponse(BaseModel):
    """CPU/RAM/disk samples per host, oldest first (#5220)."""

    window_seconds: float
    interval_seconds: float
    hosts: dict[str, list[host_metric_history.HostMetricSample]]


# Kept out of the published OpenAPI snapshot until the sparkline UI consumes it (#5220).
@router.get(
    "/api/fleet/host-history",
    dependencies=[Depends(require_fleet_peer)],
    response_model=HostHistoryResponse,
    include_in_schema=False,
)
async def get_host_history(request: Request, host: str | None = None) -> Any:
    """Return the bounded CPU/RAM/disk history of every fleet host, or of ``host`` only."""
    if should_proxy_fleet_to_hub(request):
        return await proxy_to_hub(request)
    history = await asyncio.to_thread(host_metric_history.get_history)
    hosts = await asyncio.to_thread(history.snapshot, now=datetime.now(UTC))
    if host is not None:
        hosts = {name: samples for name, samples in hosts.items() if name == host}
    return HostHistoryResponse(window_seconds=history.window_s, interval_seconds=history.interval_s, hosts=hosts)


async def host_history_loop() -> None:
    """Refresh the fleet aggregate on a timer; each collection records host history (#5220)."""

    async def collect() -> dict[str, Any]:
        return await _collect_fleet_status(exclude_pools=False)

    async def refresh() -> dict[str, Any]:
        return await serve_fleet_status(fleet_status_cache_key(exclude_pools=False), collect)

    history = await asyncio.to_thread(host_metric_history.get_history)
    await host_metric_history.poll_loop(refresh, interval_s=history.interval_s)


class _DrillFailureBody(BaseModel):
    machine: str = Field(..., min_length=1, max_length=128)
    detail: str = Field(..., min_length=1, max_length=4000)


@router.post("/api/fleet/backup/drill-failure")
async def post_backup_drill_failure(
    body: _DrillFailureBody,
    _peer: str = Depends(require_fleet_peer),
) -> dict[str, bool]:
    emit_restore_drill_failure_alert(body.machine, body.detail)
    return {"ok": True}


# /api/health is defined in backend/health.py and registered via _health_router.
