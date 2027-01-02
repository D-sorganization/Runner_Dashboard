"""Fleet Home rows: host > repo > lane > PR, plus an Unattributed row (#5217, epic #5222).

``build_host_rows`` is a pure join over three reads that already exist: fleet status,
coordination sessions and the open-PR inventory. Hub sessions live in memory, so a hub
restart forgets which host a lane ran on. Open PRs come from GitHub, so any PR that no
live lane claims is listed under Unattributed instead of vanishing.
"""

from __future__ import annotations

import asyncio
import functools
import re
from collections.abc import Awaitable, Iterable
from typing import Any

from cache_utils import cache_get_swr
from coordination import hub_sessions, service
from fleet_events_snapshots import nodes_from_fleet_status
from fleet_status_cache import fleet_status_cache_key, serve_fleet_status
from machine_registry import build_machine_registry_index, load_machine_registry

SOURCE_WAIT_S = 4.0
OPEN_PRS_CACHE_KEY = "fleet:host-lanes:open-prs:v1"
OPEN_PRS_FRESH_TTL_S = 60.0
OPEN_PRS_STALE_TTL_S = 900.0
OPEN_PRS_LIMIT = 2000

_TARGET_NUMBER = re.compile(r"(?:#|\b(?:issue|pr|pull)[:/])(\d+)$", re.IGNORECASE)
_PR_FIELDS = ("number", "title", "url", "draft", "head_ref")
_LANE_FIELDS = ("session", "agent", "provider", "machine", "source", "status", "issue", "branch", "target")
# Lanes-by-model tile (#5675): identity fields a lane may explicitly carry. They are
# shown only when present and valid; a missing or malformed value stays None (shown
# as unknown) and is never inferred from the agent name or any other field.
_LANE_TEXT_FIELDS = ("model", "reasoning", "effort")
_SURFACE_FIELDS = ("surface", "placement", "location")
_MAX_LANE_TEXT = 128


def _lane_text(value: object) -> str | None:
    """A trimmed short string, else None. Bools, numbers (incl. NaN/inf) and containers are rejected."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:_MAX_LANE_TEXT] if text and len(text) <= _MAX_LANE_TEXT else None


def _lane_surface(session: dict[str, Any], resolved_host: str | None) -> str | None:
    """Explicit host/cloud placement only; a resolved host row is factual placement on that host."""
    for field in _SURFACE_FIELDS:
        raw = session.get(field)
        if isinstance(raw, str) and raw.strip().casefold() in ("host", "cloud"):
            return raw.strip().casefold()
    return "host" if resolved_host else None


def _token(name: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _bare_repo(name: object) -> str:
    return str(name or "").rsplit("/", 1)[-1]


class _HostResolver:
    """Map a lane's ``machine`` to a fleet-status host by name, hostname or registry alias."""

    def __init__(self, status: dict[str, dict[str, Any]], registry: dict[str, Any]) -> None:
        self._index = build_machine_registry_index(registry)
        self._hosts: dict[str, str] = {}
        # Exact names win over hostnames, and both win over registry aliases.
        for host in status:
            self._hosts.setdefault(_token(host), host)
        for host, record in status.items():
            self._hosts.setdefault(_token(record.get("hostname")), host)
        for host in status:
            self._hosts.setdefault(self._registry_name(_token(host)), host)
        self._hosts.pop("", None)

    def _registry_name(self, token: str) -> str:
        return _token((self._index.get(token) or {}).get("name"))

    def resolve(self, machine: object) -> str | None:
        token = _token(machine)
        return self._hosts.get(token) or self._hosts.get(self._registry_name(token))


def _lane_numbers(session: dict[str, Any]) -> set[int]:
    """Issue or PR numbers the lane names. GitHub shares one number space per repo."""
    numbers = {int(session["issue"])} if session.get("issue") else set()
    match = _TARGET_NUMBER.search(str(session.get("target") or "").strip())
    if match:
        numbers.add(int(match.group(1)))
    return numbers


def _linked_prs(session: dict[str, Any], repo_prs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    branch = str(session.get("branch") or "")
    numbers = _lane_numbers(session)
    return [
        pr
        for pr in repo_prs
        if (branch and pr.get("head_ref") == branch)
        or pr.get("number") in numbers
        or numbers.intersection(pr.get("linked_issues") or [])
    ]


def _pick(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: row.get(field) for field in fields}


def _repo_rows(lanes: list[dict[str, Any]], loose_prs: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """Group lanes (and PRs that belong to no lane) by repo, case-insensitively."""
    rows: dict[str, dict[str, Any]] = {}

    def row(repo: str) -> dict[str, Any]:
        return rows.setdefault(repo.casefold(), {"repo": repo, "lanes": [], "prs": []})

    for lane in sorted(lanes, key=lambda item: str(item["session"])):
        row(lane["repo"])["lanes"].append(lane)
    for pr in loose_prs:
        row(_bare_repo(pr.get("repository")))["prs"].append(_pick(pr, _PR_FIELDS))
    return [rows[key] for key in sorted(rows)]


def build_host_rows(
    status: dict[str, Any],
    sessions: list[dict[str, Any]],
    prs: list[dict[str, Any]],
    *,
    registry: dict[str, Any],
) -> dict[str, Any]:
    """Join live lanes to hosts and open PRs.

    Pre: ``status`` went through ``with_host_telemetry_freshness``; ``sessions`` are live.
    Post: every session appears exactly once, under its host or under ``unattributed``.
    Every open PR appears under each lane it links to, or once under ``unattributed``.
    ``unattributed`` is always present, and each host has a non-empty ``sample_label``.
    """
    hosts = {k: v for k, v in status.items() if not str(k).startswith("_") and isinstance(v, dict)}
    online = {node.name: node.online for node in nodes_from_fleet_status(hosts)}
    resolver = _HostResolver(hosts, registry)
    prs_by_repo: dict[str, list[dict[str, Any]]] = {}
    for pr in prs:
        prs_by_repo.setdefault(_bare_repo(pr.get("repository")).casefold(), []).append(pr)

    lanes: dict[str | None, list[dict[str, Any]]] = {}
    claimed: set[int] = set()
    for session in sessions:
        repo = _bare_repo(session.get("repo"))
        linked = _linked_prs(session, prs_by_repo.get(repo.casefold(), []))
        claimed.update(id(pr) for pr in linked)
        resolved = resolver.resolve(session.get("machine"))
        lane = {
            **_pick(session, _LANE_FIELDS),
            **{field: _lane_text(session.get(field)) for field in _LANE_TEXT_FIELDS},
            "surface": _lane_surface(session, resolved),
            "repo": repo,
            "prs": [_pick(pr, _PR_FIELDS) for pr in linked],
        }
        lanes.setdefault(resolved, []).append(lane)

    rows = []
    for host in sorted(hosts, key=str.casefold):
        sampled_at = hosts[host].get("_sampled_at")
        rows.append(
            {
                "host": host,
                "online": online[host],
                "stale": bool(hosts[host].get("stale")),
                "_sampled_at": sampled_at,
                "sample_label": f"Last sampled {sampled_at}" if sampled_at else "No sample since hub start",
                "repos": _repo_rows(lanes.get(host, [])),
            }
        )
    loose = [pr for pr in prs if id(pr) not in claimed]
    return {"hosts": rows, "unattributed": {"repos": _repo_rows(lanes.get(None, []), loose)}}


async def _fleet_status() -> dict[str, Any]:
    from routers.fleet import _collect_fleet_status  # noqa: PLC0415 — routers import coordination

    collect = functools.partial(_collect_fleet_status, exclude_pools=False)
    return await serve_fleet_status(fleet_status_cache_key(exclude_pools=False), collect)


async def _open_prs() -> dict[str, Any]:
    """Open PRs of recently active repos. A slow GitHub read keeps running in the background."""
    from routers import repos as repos_mod  # noqa: PLC0415 — routers import coordination

    async def collect() -> dict[str, Any]:
        repos = [r["full_name"] for r in await repos_mod._get_recent_org_repos(limit=50)]  # noqa: SLF001
        return await repos_mod._pr_inventory.fetch_all_prs(repos, limit=OPEN_PRS_LIMIT)  # noqa: SLF001

    def on_timeout() -> dict[str, Any]:
        raise TimeoutError("still loading")

    return await cache_get_swr(
        OPEN_PRS_CACHE_KEY,
        collect,
        fresh_ttl=OPEN_PRS_FRESH_TTL_S,
        stale_ttl=OPEN_PRS_STALE_TTL_S,
        wait_timeout=SOURCE_WAIT_S,
        on_timeout=on_timeout,
    )


async def _read(what: str, read: Awaitable[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[str]]:
    """One bounded source read. Post: never raises; ``None`` plus a warning on failure."""
    try:
        return await asyncio.wait_for(read, timeout=SOURCE_WAIT_S + 1.0), []
    except TimeoutError as exc:
        return None, [f"{what} unavailable: {exc or 'timed out'}"]
    except Exception as exc:  # noqa: BLE001 — one failed source must not blank the other rows
        return None, [f"{what} unavailable: {exc}"]


async def host_lanes() -> dict[str, Any]:
    """Host rows for Fleet Home. Post: never raises; a failed source is named in ``warnings``."""
    (status, w_status), (board, w_board), (prs, w_prs) = await asyncio.gather(
        _read("fleet status", _fleet_status()),
        _read("coordination sessions", service.sessions(None)),
        _read("open PRs", _open_prs()),
    )
    warnings = [*w_status, *w_board, *w_prs]
    if status and status.get("_warming"):
        warnings.append("fleet status unavailable: still loading")
    if board is None:
        sessions = hub_sessions.list_sessions()
    else:
        sessions = hub_sessions.with_hub_machines(board.get("sessions", []))
        warnings.extend(board.get("warnings", []))
        if not board.get("available") and board.get("reason") not in warnings:
            warnings.append(f"board sessions unavailable: {board.get('reason') or 'unknown reason'}")
    if prs is not None:
        warnings.extend(prs.get("errors", []))
    rows = build_host_rows(status or {}, sessions, (prs or {}).get("items", []), registry=load_machine_registry())
    return {**rows, "prs_available": prs is not None, "warnings": warnings, "generated_at": service.now_iso()}
