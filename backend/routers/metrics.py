# ruff: noqa: B008
"""Lightweight Prometheus text exporter for fleet & staff telemetry (#2611)."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Response
from identity import Principal, require_scope

log = logging.getLogger("dashboard.metrics")
router = APIRouter(tags=["metrics"])
_METRICS_READ = require_scope("staff.read")
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_LABEL_RE = re.compile(r"[^a-zA-Z0-9_.:-]")
_SNAPSHOT_OVERRIDE: Callable[[], dict[str, Any]] | None = None
#: #4773: merges_1h reads the route-cached overload snapshot, tolerating a stale entry.
_MERGES_CACHE_MAX_AGE_S = 600.0


def sanitize_metric_label(value: str) -> str:
    """Sanitize a Prometheus label value (DbC: non-empty ASCII identifier)."""
    cleaned = _LABEL_RE.sub("_", str(value or "").strip())[:64]
    return cleaned or "unknown"


def collect_metrics_snapshot() -> dict[str, Any]:
    """Read local cached fleet and staff state without remote HTTP fan-out."""
    if _SNAPSHOT_OVERRIDE is not None:
        return _SNAPSHOT_OVERRIDE()

    from cache_utils import cache_get  # noqa: PLC0415
    from fleet_status_cache import fleet_status_cache_key  # noqa: PLC0415
    from machine_registry import load_machine_registry  # noqa: PLC0415
    from staff.classifier import format_attention_items  # noqa: PLC0415
    from staff.exclusions import active_exclusions  # noqa: PLC0415
    from staff.holds import holds_metrics_snapshot  # noqa: PLC0415
    from staff.runner import get_runner  # noqa: PLC0415

    from staff import fleet as staff_fleet  # noqa: PLC0415

    runner = get_runner()
    board = staff_fleet.local_board(runner)
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    recent = runner.store.list_runs(limit=200, since=since)

    status_counts = {"ok": 0, "failed": 0, "blocked": 0}
    spend_by_provider: dict[str, float] = {}
    for run in recent:
        st = getattr(run, "status", "")
        if st in ("succeeded", "ok", "completed"):
            status_counts["ok"] += 1
        elif st in ("failed", "error", "timed_out"):
            status_counts["failed"] += 1
        elif st in ("blocked", "cancelled", "canceled"):
            status_counts["blocked"] += 1
        prov = sanitize_metric_label(getattr(run, "provider", "") or "local")
        cost = float(getattr(run, "cost_usd", 0.0) or 0.0)
        spend_by_provider[prov] = spend_by_provider.get(prov, 0.0) + cost

    if not spend_by_provider:
        spend_by_provider["total"] = float(board.get("spend_today_usd") or 0.0)

    cordoned = {str(ex.get("machine") or ex.get("node") or "") for ex in active_exclusions() if isinstance(ex, dict)}
    cached_fleet = (
        cache_get(fleet_status_cache_key(exclude_pools=True), 3600.0)
        or cache_get(fleet_status_cache_key(exclude_pools=False), 3600.0)
        or {}
    )
    nodes: dict[str, dict[str, Any]] = {}
    for machine in load_machine_registry().get("machines", []):
        name = str(machine.get("name") or machine.get("hostname") or "").strip()
        if name:
            nodes[name] = {
                "online": int(name == runner.machine),
                "cordon": int(name in cordoned),
                # No reading yet: 0 here would read to the watchdog as an empty disk (#4773).
                "disk_free_bytes": None,
            }
    for key, payload in cached_fleet.items() if isinstance(cached_fleet, dict) else []:
        if key.startswith("_") or not isinstance(payload, dict):
            continue
        online = int(not payload.get("offline") and payload.get("status") != "offline")
        disk = payload.get("disk") or payload.get("system", {}).get("disk") or {}
        free_b = int(disk.get("free_bytes") or float(disk.get("free_gb", 0.0) or 0.0) * (1024**3))
        nodes[str(key)] = {
            "online": online,
            "cordon": int(str(key) in cordoned or bool(payload.get("cordoned"))),
            "disk_free_bytes": max(0, free_b) if disk else None,
        }

    liveness = board.get("liveness") or []
    liveness_alerts = [item for item in liveness if isinstance(item, dict) and item.get("state") in ("late", "dead")]
    ci_slo = cache_get("ci_slo_metrics", 86400.0) or {}
    andon = cache_get("andon_metrics", 86400.0) or {}
    # #2766: PRs red for more than 24h with zero CI-fix attempts, refreshed by the sweep
    # (``ci_fix_service.run_ci_fix_sweep``); 0 until the first sweep has run.
    ci_fix_red = cache_get("ci_fix_red_24h_zero_fix_total", 86400.0) or {}
    activity: dict[str, Any] = {}
    try:
        from activity_transcript import activity_metrics_snapshot  # noqa: PLC0415

        activity = activity_metrics_snapshot()
    except Exception:
        activity = {}
    return {
        "nodes": nodes,
        "in_flight": len(board.get("running", [])) + len(board.get("queued", [])),
        "runs_24h": status_counts,
        "spend_today_usd": spend_by_provider,
        "attention_items": len(format_attention_items(recent)),
        "liveness_alerts": len(liveness_alerts),
        "holds_active": len(staff_fleet.holds_snapshot()),
        "holds_load_errors_total": holds_metrics_snapshot()["load_errors_total"],
        "holds_corrupt": holds_metrics_snapshot()["corrupt"],
        "ci_slo": ci_slo if isinstance(ci_slo, dict) else {},
        "andon": andon if isinstance(andon, dict) else {},
        "activity": activity,
        "ci_fix_red_24h_zero_fix_total": int(ci_fix_red.get("count", 0)) if isinstance(ci_fix_red, dict) else 0,
        "agent_tokens": _agent_token_rows(),
        "review_arm": _review_arm_status(),
        "active_lanes": _active_lane_counts(),
        "merges_1h": _merges_1h_by_repo(),
        "watchdog_rows": _watchdog_rows(nodes, in_flight=len(board.get("running", [])) + len(board.get("queued", []))),
    }


def _watchdog_rows(nodes: dict[str, dict[str, Any]], *, in_flight: int) -> list[dict[str, Any]]:
    """Fleet health watchdog rows (#3934 S2): per-host anomaly/disk-fill projection."""
    from host_trend_watchdog import get_registry  # noqa: PLC0415

    annotated = {name: {**info, "in_flight": in_flight} for name, info in nodes.items()}
    return get_registry().observe(annotated, now=datetime.now(UTC))


def _agent_token_rows() -> list[dict[str, Any]]:
    """Agent token health rows (#3895); empty when the identity store is unavailable."""
    try:
        from agent_token_health import token_health_report  # noqa: PLC0415
        from identity import identity_manager  # noqa: PLC0415

        return token_health_report(identity_manager)
    except Exception:  # noqa: BLE001 - metrics must render without the identity store
        log.warning("agent token health unavailable for /api/metrics", exc_info=True)
        return []


def _review_arm_status() -> dict[str, Any] | None:
    """pr-remediator status (#4773); None when the in-process service is unavailable."""
    try:
        from staff.review_arm import runtime  # noqa: PLC0415

        status = runtime.status()
    except Exception:  # noqa: BLE001 — metrics must render without the reviewer service
        log.warning("review-arm status unavailable for /api/metrics", exc_info=True)
        return None
    return status if isinstance(status, dict) else None


def _active_lane_counts() -> dict[str, int] | None:
    """Live hub-registered lane sessions per repo (#4773); None if the registry fails."""
    try:
        from coordination.hub_sessions import list_sessions  # noqa: PLC0415

        rows = list_sessions()
    except Exception:  # noqa: BLE001 — metrics must render without the session registry
        log.warning("hub session registry unavailable for /api/metrics", exc_info=True)
        return None
    counts: dict[str, int] = {}
    for row in rows if isinstance(rows, list) else []:
        repo = sanitize_metric_label(str(row.get("repo") or "").strip().casefold() or "unassigned")
        counts[repo] = counts.get(repo, 0) + 1
    return counts


def _merges_1h_by_repo() -> dict[str, int] | None:
    """Per-repo merged PRs in the last hour from cached overload snapshots; None on failure (#4773)."""
    try:
        from cache_utils import cache_get  # noqa: PLC0415
        from coordination.overload import DEFAULT_OPEN_COUNT_THRESHOLD, overload_cache_key  # noqa: PLC0415
        from staff.review_arm.policy import DEFAULT_REPOS  # noqa: PLC0415

        out: dict[str, int] = {}
        for repo in DEFAULT_REPOS:
            key = overload_cache_key(repo, DEFAULT_OPEN_COUNT_THRESHOLD)
            snapshot = cache_get(key, _MERGES_CACHE_MAX_AGE_S)
            if not isinstance(snapshot, dict):
                continue
            window = (snapshot.get("windows") or {}).get("1h") or {}
            count = window.get("merge_count")
            if isinstance(count, bool) or not isinstance(count, int | float):
                continue
            out[sanitize_metric_label(repo)] = int(count)
        return out
    except Exception:  # noqa: BLE001 — metrics must render without the cache
        log.warning("overload merges metric unavailable for /api/metrics", exc_info=True)
        return None


def render_prometheus_text(snapshot: dict[str, Any]) -> str:
    """Render a telemetry snapshot into Prometheus 0.0.4 exposition text."""
    lines = [
        "# HELP rd_node_online Whether the fleet node is online (1) or offline (0).",
        "# TYPE rd_node_online gauge",
    ]
    nodes = snapshot.get("nodes") or {}
    for node, info in sorted(nodes.items()):
        lbl = sanitize_metric_label(node)
        lines.append(f'rd_node_online{{node="{lbl}"}} {int(info.get("online", 0))}')

    lines.extend(
        [
            "# HELP rd_node_cordon Whether the fleet node is cordoned/excluded (1) or active (0).",
            "# TYPE rd_node_cordon gauge",
        ]
    )
    for node, info in sorted(nodes.items()):
        lbl = sanitize_metric_label(node)
        lines.append(f'rd_node_cordon{{node="{lbl}"}} {int(info.get("cordon", 0))}')

    lines.extend(
        [
            "# HELP rd_node_disk_free_bytes Free disk space in bytes on the node runner volume.",
            "# TYPE rd_node_disk_free_bytes gauge",
        ]
    )
    for node, info in sorted(nodes.items()):
        free = info.get("disk_free_bytes")
        if free is None:  # no telemetry: omit the series rather than report an empty disk (#4773)
            continue
        lines.append(f'rd_node_disk_free_bytes{{node="{sanitize_metric_label(node)}"}} {int(free)}')

    lines.extend(
        [
            "# HELP rd_staff_runs_in_flight Currently running or queued staff runs.",
            "# TYPE rd_staff_runs_in_flight gauge",
            f"rd_staff_runs_in_flight {int(snapshot.get('in_flight', 0))}",
            "# HELP rd_staff_runs_24h_total Staff runs in the last 24 hours by terminal status.",
            "# TYPE rd_staff_runs_24h_total counter",
        ]
    )
    runs_24h = snapshot.get("runs_24h") or {}
    for status in ("ok", "failed", "blocked"):
        lines.append(f'rd_staff_runs_24h_total{{status="{status}"}} {int(runs_24h.get(status, 0))}')

    lines.extend(
        [
            "# HELP rd_spend_today_usd Today's estimated spend in USD by provider.",
            "# TYPE rd_spend_today_usd gauge",
        ]
    )
    for prov, usd in sorted((snapshot.get("spend_today_usd") or {}).items()):
        lbl = sanitize_metric_label(prov)
        lines.append(f'rd_spend_today_usd{{provider="{lbl}"}} {float(usd):.4f}')

    lines.extend(
        [
            "# HELP rd_attention_items_total Active items in the staff attention queue.",
            "# TYPE rd_attention_items_total gauge",
            f"rd_attention_items_total {int(snapshot.get('attention_items', 0))}",
            "# HELP rd_liveness_alerts_total Active scheduled-role liveness alerts.",
            "# TYPE rd_liveness_alerts_total gauge",
            f"rd_liveness_alerts_total {int(snapshot.get('liveness_alerts', 0))}",
            "# HELP rd_holds_active_total Active fleet/staff holds.",
            "# TYPE rd_holds_active_total gauge",
            f"rd_holds_active_total {int(snapshot.get('holds_active', 0))}",
            "# HELP rd_holds_load_errors_total Total times staff_holds.json failed closed on load.",
            "# TYPE rd_holds_load_errors_total counter",
            f"rd_holds_load_errors_total {int(snapshot.get('holds_load_errors_total', 0))}",
            "# HELP rd_holds_corrupt Whether staff_holds.json is currently failing closed (1=corrupt, 0=ok).",
            "# TYPE rd_holds_corrupt gauge",
            f"rd_holds_corrupt {int(snapshot.get('holds_corrupt', 0))}",
            "# HELP rd_ci_fix_red_24h_zero_fix_total Open PRs red >24h with zero CI-fix attempts.",
            "# TYPE rd_ci_fix_red_24h_zero_fix_total gauge",
            f"rd_ci_fix_red_24h_zero_fix_total {int(snapshot.get('ci_fix_red_24h_zero_fix_total', 0))}",
        ]
    )
    ci_slo = snapshot.get("ci_slo") or {}
    review_arm = snapshot.get("review_arm")
    if isinstance(review_arm, dict) and review_arm.get("enabled"):
        arm_counts = review_arm.get("counts") or {}
        lines += [
            "# HELP rd_review_arm_clean_unarmed CLEAN merge-state PRs still unarmed in the last intake cycle.",
            "# TYPE rd_review_arm_clean_unarmed gauge",
            f"rd_review_arm_clean_unarmed {int(arm_counts.get('clean_unarmed', 0))}",
            "# HELP rd_review_arm_escalation_ratio Share of evaluated decisions escalated in the stall window.",
            "# TYPE rd_review_arm_escalation_ratio gauge",
            f"rd_review_arm_escalation_ratio {float(review_arm.get('escalation_ratio') or 0.0):.4f}",
        ]
        scans = review_arm.get("last_complete_scan") or {}
        if isinstance(scans, dict) and scans:
            lines += [
                "# HELP rd_review_arm_last_complete_scan_timestamp_seconds Last error-free scan, Unix seconds.",
                "# TYPE rd_review_arm_last_complete_scan_timestamp_seconds gauge",
            ]
            for repo, stamp in sorted(scans.items()):
                try:
                    parsed = datetime.fromisoformat(str(stamp or "").replace("Z", "+00:00"))
                except ValueError:
                    continue
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                lines.append(
                    f'rd_review_arm_last_complete_scan_timestamp_seconds{{repo="{sanitize_metric_label(repo)}"}} '
                    f"{parsed.timestamp():.0f}"
                )
    active_lanes = snapshot.get("active_lanes")
    if isinstance(active_lanes, dict):
        lines += [
            "# HELP rd_active_lanes Live hub-registered lane sessions per repo.",
            "# TYPE rd_active_lanes gauge",
        ]
        if not active_lanes:
            lines.append("rd_active_lanes 0")
        lines += [f'rd_active_lanes{{repo="{repo}"}} {count}' for repo, count in sorted(active_lanes.items())]
    merges_1h = snapshot.get("merges_1h")
    if isinstance(merges_1h, dict) and merges_1h:
        lines += [
            "# HELP rd_fleet_merges_1h PRs merged in the last hour per repo (from the cached overload snapshot).",
            "# TYPE rd_fleet_merges_1h gauge",
        ]
        lines += [f'rd_fleet_merges_1h{{repo="{repo}"}} {count}' for repo, count in sorted(merges_1h.items())]
    activity = snapshot.get("activity") or {}
    if isinstance(activity, dict) and activity:
        lines += [
            "# HELP rd_activity_ingest_events_total Activity transcript chunks accepted.",
            "# TYPE rd_activity_ingest_events_total counter",
            f"rd_activity_ingest_events_total {int(activity.get('ingest_events', 0))}",
            "# TYPE rd_activity_spool_bytes gauge",
            f"rd_activity_spool_bytes {int(activity.get('store_bytes', 0))}",
            "# TYPE rd_activity_spool_depth gauge",
            f"rd_activity_spool_depth {int(activity.get('spool_depth', 0))}",
            "# TYPE rd_activity_gaps_total counter",
            f"rd_activity_gaps_total {int(activity.get('gaps_total', 0))}",
        ]
        lines += [
            f'rd_activity_ingest_rejects_total{{code="{code}"}} {int(activity.get(f"reject_{code}", 0))}'
            for code in ("413", "429", "409")
        ]
    if isinstance(ci_slo, dict) and ci_slo.get("metrics"):
        lines.extend(
            [
                "# TYPE rd_ci_slo_ok gauge",
                f"rd_ci_slo_ok {1 if ci_slo.get('ok') else 0}",
            ]
        )
    andon = snapshot.get("andon") or {}
    if isinstance(andon, dict) and isinstance(andon.get("metrics"), dict):
        am = andon["metrics"]
        dup_prs = int(am.get("duplicate_fix_prs_total", am.get("duplicate_fix_prs", 0)))
        max_issue_prs = int(am.get("open_prs_per_issue_max", am.get("max_open_prs_per_issue", 0)))
        lines.extend(
            [
                "# TYPE rd_andon_backlog_total gauge",
                f"rd_andon_backlog_total {int(am.get('andon_backlog', 0))}",
                "# TYPE rd_andon_to_card_p90_minutes gauge",
                f"rd_andon_to_card_p90_minutes {float(am.get('andon_to_card_p90_minutes', 0.0)):.2f}",
                "# TYPE rd_andon_duplicate_fix_prs_total gauge",
                f"rd_andon_duplicate_fix_prs_total {dup_prs}",
                "# TYPE rd_andon_max_open_prs_per_issue gauge",
                f"rd_andon_max_open_prs_per_issue {max_issue_prs}",
                "# TYPE rd_andon_unlinked_pr_share gauge",
                f"rd_andon_unlinked_pr_share {float(am.get('unlinked_pr_share', 0.0)):.4f}",
                "# TYPE rd_andon_red_main_ttff_p90_minutes gauge",
                f"rd_andon_red_main_ttff_p90_minutes {float(am.get('red_main_ttff_p90_minutes', 0.0)):.2f}",
            ]
        )
    agent_tokens = snapshot.get("agent_tokens") or []
    if agent_tokens:
        from agent_token_health import render_token_health_lines  # noqa: PLC0415

        lines.extend(render_token_health_lines(agent_tokens))
    watchdog_rows = snapshot.get("watchdog_rows") or []
    if watchdog_rows:
        from host_trend_watchdog import render_watchdog_lines  # noqa: PLC0415

        lines.extend(render_watchdog_lines(watchdog_rows))
    lines.append("")
    return "\n".join(lines)


@router.get("/api/metrics", include_in_schema=False)
@router.get("/api/v1/metrics", include_in_schema=False)
async def get_prometheus_fleet_metrics(
    _peer: Principal = Depends(_METRICS_READ),
) -> Response:
    """Return fleet and staff telemetry in Prometheus 0.0.4 text format."""
    body = render_prometheus_text(collect_metrics_snapshot())
    return Response(
        content=body,
        media_type=PROMETHEUS_CONTENT_TYPE,
        headers={"Cache-Control": "no-store"},
    )
