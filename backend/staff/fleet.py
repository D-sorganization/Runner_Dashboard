"""Fleet-wide view of staff runs: peer discovery, board aggregation, placement, forwarding.

Issues #1195 (hub fan-out board + summary) and #1197 (machine targeting).

The hub asks every peer node for its *local* ``/api/staff/board`` and merges
the answers; a node that cannot be reached is reported as ``offline`` rather
than failing the whole board (orthogonality of failure domains, same rule as
``/api/fleet/status``). Dispatches aimed at another machine are forwarded to
that node's ``/api/staff/{role}/run`` with the fleet bearer token.

HTTP calls go through two small injectable functions (``get_json`` /
``post_json``) so tests never touch the network.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from dashboard_config import FLEET_NODES, HOSTNAME, RUNNER_ALIASES
from fleet_autoconfig import derive_fleet_nodes_from_registry
from machine_registry import load_machine_registry
from peer_probe import read_peer
from staff.adapters import available_providers, chat_only_providers
from staff.barb_lease_fence import BarbClaim
from staff.liveness import _parse_iso
from staff.rm_sync import source_status
from staff.store import ACTIVE_STATUSES
from staff.usage import today_iso

from staff import liveness as staff_liveness

log = logging.getLogger("dashboard.staff.fleet")

PEER_TIMEOUT_SECONDS = float(os.environ.get("STAFF_PEER_TIMEOUT_SECONDS", "12"))
PEER_STALE_GRACE_SECONDS = float(os.environ.get("STAFF_PEER_STALE_GRACE_SECONDS", "120"))
SCHEDULER_WATCHDOG_DEBOUNCE_SECONDS = float(os.environ.get("STAFF_SCHEDULER_WATCHDOG_DEBOUNCE_SECONDS", "300"))
_LAST_GOOD_PEER_BOARD: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_LAST_SCHEDULER_ALERT_AT: dict[str, float] = {}
_SCHEDULER_ALERT_LOCK = threading.Lock()
LOCAL_MACHINE_ALIASES = frozenset({"local", "", "self", "here"})

GetJson = Callable[[str, dict[str, str]], Awaitable[dict[str, Any]]]
PostJson = Callable[[str, dict[str, Any], dict[str, str]], Awaitable[tuple[int, dict[str, Any]]]]


async def _get_json(url: str, headers: dict[str, str]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=PEER_TIMEOUT_SECONDS) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {"value": data}


async def _post_json(url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
    async with httpx.AsyncClient(timeout=PEER_TIMEOUT_SECONDS * 5) as client:
        resp = await client.post(url, json=body, headers=headers)
        try:
            data = resp.json()
        except ValueError:
            data = {"detail": resp.text[:500]}
        return resp.status_code, data if isinstance(data, dict) else {"value": data}


get_json: GetJson = _get_json
post_json: PostJson = _post_json


def fleet_headers() -> dict[str, str]:
    """Headers for hub → node calls: fleet bearer token (if configured) + CSRF sentinel."""
    headers = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
    token = os.environ.get("HUB_FLEET_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def peer_nodes() -> dict[str, str]:
    """Name → base URL of every other dashboard node (env first, registry second)."""
    nodes = dict(FLEET_NODES)
    if not nodes and os.environ.get("AUTODERIVE_FLEET_NODES", "1").lower() not in {
        "0",
        "false",
        "no",
        "",
    }:
        try:
            nodes = derive_fleet_nodes_from_registry(
                load_machine_registry(),
                display_name=HOSTNAME,
                platform_node="",
                runner_aliases=RUNNER_ALIASES,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("staff.fleet: registry-derived peers unavailable: %s", exc)
            nodes = {}
    return {name: url.rstrip("/") for name, url in nodes.items()}


def resolve_machine(name: str, local_machine: str, peers: dict[str, str]) -> str | None:
    """Map a requested machine name to a peer key, ``"local"`` or ``None`` (unknown).

    Matching is case-insensitive and tolerant of the local host's own name.
    """
    wanted = name.strip().lower()
    if wanted in LOCAL_MACHINE_ALIASES or wanted == local_machine.lower():
        return "local"
    for key in peers:
        if key.lower() == wanted:
            return key
    return None


def _stale_peer_board(key: tuple[str, str]) -> dict[str, Any] | None:
    """Last-good board for ``key`` when younger than the grace window, marked stale."""
    cached = _LAST_GOOD_PEER_BOARD.get(key)
    if cached is None:
        return None
    age = time.monotonic() - cached[0]
    if not 0.0 <= age <= PEER_STALE_GRACE_SECONDS:
        return None
    return {**cached[1], "status": "online", "stale": True, "stale_age_seconds": round(age, 1)}


async def fetch_peer_board(name: str, url: str, *, budget_seconds: float | None = None) -> tuple[str, dict[str, Any]]:
    """Fit both attempts inside the shorter of the caller and staff timeouts."""
    budget = PEER_TIMEOUT_SECONDS if budget_seconds is None else min(PEER_TIMEOUT_SECONDS, budget_seconds)
    key = (name, url)
    try:
        headers = fleet_headers()
        data = await read_peer(lambda: get_json(f"{url}/api/staff/board?local=1", headers), budget_s=budget)
        data["status"] = "online"
        _LAST_GOOD_PEER_BOARD[key] = (time.monotonic(), dict(data))
        return name, data
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
            _LAST_GOOD_PEER_BOARD.pop(key, None)
        elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            stale_board = _stale_peer_board(key)
            if stale_board is not None:
                log.info("staff.fleet: peer %s timed out (%s); serving cached board", name, exc)
                return name, stale_board
        log.info("staff.fleet: peer %s board unavailable: %s", name, exc)
        return name, {"machine": name, "status": "offline", "error": str(exc)[:200]}


async def fetch_peer_boards_bounded(
    peers: dict[str, str], budget_seconds: float
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Fetch peer boards concurrently, giving up on stragglers after ``budget_seconds`` (#4619).

    Pre: ``budget_seconds`` > 0.
    Post: never blocks longer than the budget (plus cancellation). Returns ``(online_boards, warnings)``.
    A straggler contributes its last-good board (marked stale) when one is fresh enough, otherwise it
    is omitted; every straggler, offline peer and stale board is named in ``warnings`` so callers can
    report an incomplete view truthfully.
    """
    if budget_seconds <= 0:
        raise ValueError("budget_seconds must be positive")
    boards: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    tasks = {
        asyncio.ensure_future(fetch_peer_board(n, u, budget_seconds=budget_seconds)): (n, u) for n, u in peers.items()
    }
    if not tasks:
        return boards, warnings
    done, pending = await asyncio.wait(tasks, timeout=budget_seconds)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    for task in done:
        name, board = task.result()
        if board.get("status") != "online":
            warnings.append(f"peer {name} unavailable: {board.get('error', 'offline')}")
        else:
            boards[name] = board
            if board.get("stale"):
                warnings.append(f"peer {name} stale ({board.get('stale_age_seconds')}s old)")
    for task in pending:
        name, url = tasks[task]
        stale_board = _stale_peer_board((name, url))
        if stale_board is not None:
            boards[name] = stale_board
            warnings.append(f"peer {name} timed out; serving stale board ({stale_board['stale_age_seconds']}s old)")
        else:
            warnings.append(f"peer {name} timed out after {budget_seconds:g}s; its runs are missing")
    return boards, warnings


def scheduler_watchdog_alerts(machines: dict[str, dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Fleet-level scheduler health alerts: no scheduler runner or stale next-fire slots."""
    online = {name: board for name, board in machines.items() if board.get("status") == "online"}
    if not any("scheduler" in board for board in online.values()):
        return []
    alerts: list[dict[str, Any]] = []
    running_hosts = [
        name
        for name, board in online.items()
        if bool((board.get("scheduler") or {}).get("enabled")) and bool((board.get("scheduler") or {}).get("running"))
    ]
    if not running_hosts:
        alerts.append(
            {
                "key": "no-running-scheduler",
                "severity": "warning",
                "title": "No running staff scheduler host",
                "detail": "No online node reports scheduler enabled and running.",
                "node": None,
            }
        )
    for name, board in online.items():
        pause = (board.get("scheduler") or {}).get("pause") or {}
        if pause.get("expired"):
            alerts.append(
                {
                    "key": f"scheduler-pause-expired:{name}",
                    "severity": "warning",
                    "title": "Staff scheduler pause TTL expired",
                    "detail": f"Node {name} scheduler pause_until {pause.get('pause_until')} has elapsed.",
                    "node": name,
                }
            )
    for name, board in online.items():
        scheduler = board.get("scheduler") or {}
        if not bool(scheduler.get("enabled")):
            continue
        tick = float(scheduler.get("tick_seconds") or 30.0)
        stale_before = now - timedelta(seconds=max(60.0, tick * 2))
        for row in scheduler.get("roles") or []:
            if not isinstance(row, dict) or not bool(row.get("enabled", True)):
                continue
            role = str(row.get("role") or "")
            nxt = _parse_iso(str(row.get("next_fire") or ""))
            if not role or nxt is None or nxt >= stale_before:
                continue
            alerts.append(
                {
                    "key": f"stale-next-fire:{name}:{role}",
                    "severity": "warning",
                    "title": f"Scheduler stale next-fire on {name}",
                    "detail": f"Role {role} next_fire {nxt.isoformat()} is behind scheduler cadence.",
                    "node": name,
                }
            )
    return alerts


def _emit_scheduler_watchdog_alerts(alerts: list[dict[str, Any]], now: datetime) -> None:
    if not alerts:
        return
    now_s = now.timestamp()
    fresh: list[dict[str, Any]] = []
    with _SCHEDULER_ALERT_LOCK:
        for alert in alerts:
            key = str(alert.get("key") or "")
            if not key:
                continue
            last = _LAST_SCHEDULER_ALERT_AT.get(key, float("-inf"))
            if now_s - last < SCHEDULER_WATCHDOG_DEBOUNCE_SECONDS:
                continue
            _LAST_SCHEDULER_ALERT_AT[key] = now_s
            fresh.append(alert)
    if not fresh:
        return
    import push  # noqa: PLC0415
    from fleet_events import FleetEvent, get_event_store  # noqa: PLC0415

    store = get_event_store()
    ts = int(now_s * 1000)
    for alert in fresh:
        store.record(
            FleetEvent(
                ts=ts,
                severity=str(alert.get("severity") or "warning"),  # type: ignore[arg-type]
                kind="watchdog",
                title=str(alert.get("title") or "Scheduler watchdog alert"),
                detail=str(alert.get("detail") or ""),
                node=alert.get("node"),
            )
        )
        push.notify(
            "staff.escalation",
            str(alert.get("title") or "Scheduler watchdog alert"),
            str(alert.get("detail") or ""),
        )


async def aggregate_board(local_board: dict[str, Any], peers: dict[str, str] | None = None) -> dict[str, Any]:
    """Merge this node's board with every peer's board into one fleet view.

    Post: ``machines`` has one entry per known node (online or offline);
    ``running``/``queued`` are the concatenation across online nodes; spend
    totals are summed per provider; ``liveness_alerts`` are the late/dead
    scheduled roles across online nodes, each tagged with its machine (#1209).
    """
    peers = peer_nodes() if peers is None else peers
    local_name = str(local_board.get("machine") or HOSTNAME)
    machines: dict[str, dict[str, Any]] = {local_name: {**local_board, "status": "online"}}
    if peers:
        results = await asyncio.gather(*[fetch_peer_board(n, u) for n, u in peers.items()])
        for name, board in results:
            machines[name] = board
    running: list[dict[str, Any]] = []
    queued: list[dict[str, Any]] = []
    spend: dict[str, float] = {}
    providers: dict[str, dict[str, bool]] = {}
    providers_cooldown: dict[str, list[dict[str, Any]]] = {}
    liveness_alerts: list[dict[str, Any]] = []
    for name, board in machines.items():
        if board.get("status") != "online":
            continue
        running.extend(board.get("running", []))
        queued.extend(board.get("queued", []))
        liveness_alerts.extend(staff_liveness.alerts(board.get("liveness") or [], name))
        for provider, usd in (board.get("spend_today_usd") or {}).items():
            if provider != "total":
                spend[provider] = round(spend.get(provider, 0.0) + float(usd), 6)
        providers[name] = dict(board.get("providers") or {})
        providers_cooldown[name] = list(board.get("providers_cooldown") or [])
    now = datetime.now(UTC)
    scheduler_alerts = scheduler_watchdog_alerts(machines, now)
    _emit_scheduler_watchdog_alerts(scheduler_alerts, now)
    spend["total"] = round(sum(v for k, v in spend.items() if k != "total"), 6)
    return {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "hub": local_name,
        "machine": local_name,
        "machines": machines,
        "online": sorted(n for n, b in machines.items() if b.get("status") == "online"),
        "offline": sorted(n for n, b in machines.items() if b.get("status") != "online"),
        "running": running,
        "queued": queued,
        "recent": [],
        "spend_today_usd": spend,
        "providers": providers,
        "providers_cooldown": providers_cooldown,
        "liveness_alerts": liveness_alerts,
        "scheduler_alerts": scheduler_alerts,
    }


def placement_candidates(board: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Keep last-known boards visible to operators without offering stale slots."""
    for name, node in (board.get("machines") or {}).items():
        if node.get("status") == "online" and not node.get("stale"):
            yield name, node


def _placement_load(node: dict[str, Any]) -> tuple[int, float, float]:
    """Staff runs first, then live CPU %, then memory % (lower is better; #4357)."""
    runs = len(node.get("running", [])) + len(node.get("queued", []))
    resources = node.get("dispatch_resources") or {}
    cpu = float(resources.get("cpu_percent", 0) or 0)
    mem = float(resources.get("mem_percent", 0) or 0)
    return runs, cpu, mem


def choose_machine(board: dict[str, Any], provider: str | None, local_name: str) -> str:
    """Pick the online machine with the lowest placement load that has ``provider`` installed.

    Load weighs in-flight staff runs, then CPU %, then memory % from each board's
    ``dispatch_resources``. Among equal loads, prefer a peer over the local hub (#4357).
    Falls back to local when nothing qualifies.
    """
    best: tuple[int, float, float, int, str] | None = None
    for name, node in placement_candidates(board):
        installed = node.get("providers") or {}
        if provider and not installed.get(provider, False):
            continue
        runs, cpu, mem = _placement_load(node)
        local_tie = 1 if name == local_name else 0
        rank = (runs, cpu, mem, local_tie, name)
        if best is None or rank < best:
            best = rank
    return best[4] if best else local_name


async def forward_run(
    url: str,
    role: str,
    body: dict[str, Any],
    on_behalf_of: str | None = None,
    barb_claim: BarbClaim | None = None,
    *,
    origin_node: str = "",
) -> tuple[int, dict[str, Any]]:
    """POST a dispatch to a peer node; returns (status_code, json)."""
    from staff.barb_origin_fence import ORIGIN_FENCE_HEADER, sign_barb_origin_fence  # noqa: PLC0415

    payload = {**body, "machine": "local"}
    headers = fleet_headers()
    if on_behalf_of:
        headers["X-Staff-On-Behalf-Of"] = on_behalf_of
    if barb_claim is not None:
        headers["X-Barb-Scope"] = barb_claim.scope
        headers["X-Barb-Lease-Epoch"] = str(barb_claim.epoch)
        if barb_claim.holder:
            headers["X-Barb-Holder"] = barb_claim.holder
        if origin_node.strip():
            headers[ORIGIN_FENCE_HEADER] = sign_barb_origin_fence(barb_claim, origin_node=origin_node)
    return await post_json(f"{url}/api/staff/{role}/run", payload, headers)


def local_board(runner: Any) -> dict[str, Any]:
    store = runner.store
    active = store.active_runs()
    recent = store.list_runs(limit=20)
    now = datetime.now(UTC)
    from routers.staff_schedule import schedule_snapshot  # noqa: PLC0415

    # The snapshot already resolves scheduler enablement and placements (#3901); reuse
    # it so liveness stays quiet on nodes/roles this machine does not schedule (#4808).
    snap = schedule_snapshot()
    suppressed = staff_liveness.alert_suppressed_roles(
        runner.roles(), runner.machine, snap["enabled"], snap["placements"]
    )
    liveness = staff_liveness.compute_liveness(
        runner.roles(), store, staff_liveness.load_scheduler_state(), now, alert_suppressed=suppressed
    )
    staff_liveness.notify_dead(liveness, runner.machine)
    try:
        from staff.availability import get_availability_metrics  # noqa: PLC0415

        avail_stats = get_availability_metrics().to_dict()
    except Exception:  # noqa: BLE001
        avail_stats = {}

    from staff.provider_auth_preflight import provider_auth_cache_snapshot  # noqa: PLC0415
    from staff.provider_cooldown import cooldown_snapshot  # noqa: PLC0415

    provider_auth = provider_auth_cache_snapshot()
    if provider_auth.get("checked_at") is None:
        from staff.provider_auth_preflight import run_preflight_and_cache  # noqa: PLC0415

        provider_auth = run_preflight_and_cache(runner.machine)
    from staff.resource_admission import sample_dispatch_resources  # noqa: PLC0415

    return {
        "machine": runner.machine,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "running": [r.to_dict() for r in active if r.status == "running"],
        "queued": [r.to_dict() for r in active if r.status in ("queued", "preparing")],
        "recent": [r.to_dict() for r in recent if r.status not in ACTIVE_STATUSES],
        "spend_today_usd": store.spend_since(today_iso()),
        "providers": available_providers(),
        "providers_cooldown": cooldown_snapshot(),
        "chat_only_providers": chat_only_providers(),
        "availability": avail_stats,
        "liveness": liveness,
        "scheduler": snap,
        "rm_source": getattr(sys.modules.get("routers.staff"), "source_status", source_status)(),
        "provider_auth": provider_auth,
        "dispatch_resources": sample_dispatch_resources().to_dict(),
    }


def holds_snapshot() -> list[dict[str, Any]]:
    """Active holds when the scheduler module (#1196) is present; empty otherwise."""
    try:
        from staff import holds as staff_holds  # noqa: PLC0415
    except ImportError:
        return []
    loader = getattr(staff_holds, "active_holds", None)
    if loader is None:
        return []
    try:
        return [dict(h) for h in loader()]
    except Exception as exc:  # noqa: BLE001
        log.warning("staff: holds unavailable: %s", exc)
        return []


# Re-export delegation helpers (module split for fleet.py line cap; #4025).
from staff.on_behalf_of import (  # noqa: E402, F401
    caller_identity,
    extract_on_behalf_of,
    hub_fleet_bearer_authenticated,
    is_fleet_peer,
    sign_on_behalf_of,
    verify_on_behalf_of,
)
