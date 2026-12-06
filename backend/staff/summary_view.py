"""Staff summary assembly for dashboard and agent fleet context (#1195, #1627).

Provides `build_staff_summary()`, the one-call brief for Barb and Orchestrator.
Split out of `routers.staff` so internal modules and chat context injectors
can call it without importing router internals (Law of Demeter).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from serving_sha import summary_fields as serving_summary_fields
from staff.anthropic_api_alerts import summary_fields as anthropic_api_summary_fields
from staff.classifier import format_attention_items
from staff.credential_mirror_health import attention_items_from_mirror_health
from staff.exclusions import active_exclusions
from staff.github_app_preflight import (
    attention_items_from_preflight,
    preflight_cache_snapshot,
    run_preflight_and_cache,
)
from staff.provider_auth_preflight import (
    aggregate_provider_auth,
    attention_items_from_provider_auth,
    provider_auth_cache_snapshot,
)
from staff.queued_attention import format_stale_queued_attention
from staff.runner import get_runner
from staff.standards_registry import load_fleet_standards

from staff import fleet as staff_fleet
from staff import friction_store

__all__ = ["build_staff_summary"]


def _operator_auth_health() -> dict[str, Any]:
    from github_app_user_oauth import aggregate_operator_auth_health  # noqa: PLC0415

    return dict(aggregate_operator_auth_health())


async def _board_sessions() -> tuple[list[dict[str, Any]], str | None]:
    """Desktop CLI and other agent sessions with live board presence (#2980); bounded, never raises."""
    from coordination.service import board_sessions_bounded  # noqa: PLC0415 — coordination imports staff

    return await board_sessions_bounded()


async def build_staff_summary() -> dict[str, Any]:
    """The one-call brief for Barb and Orchestrator (#1195).

    Precondition: None.
    Postcondition: returns flat payload dictionary containing what is in flight
    fleet-wide, items needing attention in the last 24 h on this node, spend today,
    provider availability per machine, active holds, late/dead scheduled roles (#1209),
    and the roster with schedules.
    """
    runner = get_runner()
    board_sessions_task = asyncio.create_task(_board_sessions())  # overlaps the peer fan-out below
    board_view = await staff_fleet.aggregate_board(staff_fleet.local_board(runner))
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    recent = runner.store.list_runs(limit=200, since=since)
    counts: dict[str, int] = {}
    for run in recent:
        counts[run.status] = counts.get(run.status, 0) + 1
    roles = runner.roles()
    preflight = preflight_cache_snapshot()
    if preflight.get("checked_at") is None:
        preflight = run_preflight_and_cache(roles)
    provider_auth = aggregate_provider_auth(board_view)
    if not provider_auth.get("machines"):
        local_auth = provider_auth_cache_snapshot()
        if local_auth.get("checked_at"):
            provider_auth = {
                "checked_at": local_auth.get("checked_at"),
                "machines": {runner.machine: local_auth},
            }
    auth_attention: list[dict[str, Any]] = []
    for machine_name, snap in (provider_auth.get("machines") or {}).items():
        auth_attention.extend(attention_items_from_provider_auth(snap))
        mirror = snap.get("credential_mirrors")
        if isinstance(mirror, dict):
            auth_attention.extend(attention_items_from_mirror_health(mirror, machine=machine_name))
    standards = load_fleet_standards()
    queued_attention = format_stale_queued_attention(
        runner.store.active_runs(), machine=runner.machine, active_worker_ids=runner.active_worker_run_ids()
    )
    attention = (
        attention_items_from_preflight(preflight) + auth_attention + queued_attention + format_attention_items(recent)
    )
    keep = (
        "id",
        "role",
        "provider",
        "machine",
        "repo",
        "target_ref",
        "status",
        "started_at",
        "last_line",
    )
    in_flight = [{k: r.get(k) for k in keep} for r in [*board_view["running"], *board_view["queued"]]]
    board_sessions, board_sessions_warning = await board_sessions_task
    return {
        "generated_at": board_view["generated_at"],
        "hub": board_view["hub"],
        "machines_online": board_view["online"],
        "machines_offline": board_view["offline"],
        "in_flight": in_flight,
        "board_sessions": board_sessions,
        **({"board_sessions_warning": board_sessions_warning} if board_sessions_warning else {}),
        "recent_24h": counts,
        "attention": attention[:20],
        "spend_today_usd": board_view["spend_today_usd"],
        **anthropic_api_summary_fields(runner.store),
        "providers": board_view["providers"],
        "providers_cooldown": board_view.get("providers_cooldown", {}),
        "holds": staff_fleet.holds_snapshot(),
        "exclusions_active": len(active_exclusions()),
        "liveness_alerts": board_view.get("liveness_alerts", []),
        "provider_auth": provider_auth,
        "standards_pin": standards.pin,
        "standards_source": standards.source_path,
        "standards_version": standards.version,
        "standards_attention": standards.source_path == "<builtin>",
        "standards_fallback": standards.source_path == "<builtin>",
        "roles": [
            {
                "name": s.name,
                "title": s.title,
                "schedule": s.schedule,
                "surface": s.surface,
                "retired": s.retired,
            }
            for s in sorted(roles.values(), key=lambda s: s.name)
        ],
        "operator_auth": _operator_auth_health(),
        **friction_store.open_counts(),
        **serving_summary_fields(),
    }
