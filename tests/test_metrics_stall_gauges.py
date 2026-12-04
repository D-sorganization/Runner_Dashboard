"""Stall-observability gauges exported by /api/metrics (#4773)."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from routers import metrics as metrics_router  # noqa: E402

_STAMP = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
_SCAN = 'rd_review_arm_last_complete_scan_timestamp_seconds{repo="Runner_Dashboard"}'


def _review_arm(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "role": "pr-remediator",
        "enabled": True,
        "counts": {"clean_unarmed": 4, "escalate": 2},
        "escalation_ratio": 0.42,
        "last_complete_scan": {"Runner_Dashboard": _STAMP.isoformat(), "Tools": "", "Bad": "not-a-date"},
    }
    return {**base, **over}


def test_render_exports_review_arm_stall_gauges() -> None:
    text = metrics_router.render_prometheus_text({"review_arm": _review_arm()})
    assert f"{_SCAN} {int(_STAMP.timestamp())}" in text
    assert "rd_review_arm_clean_unarmed 4" in text
    assert "rd_review_arm_escalation_ratio 0.4200" in text
    assert 'rd_review_arm_last_complete_scan_timestamp_seconds{repo="Tools"}' not in text  # empty stamp
    assert 'rd_review_arm_last_complete_scan_timestamp_seconds{repo="Bad"}' not in text  # unparseable


def test_render_gates_and_labels_per_repo_gauges() -> None:
    rendered = metrics_router.render_prometheus_text
    assert "rd_review_arm_clean_unarmed" not in rendered({})
    assert "rd_review_arm_clean_unarmed" not in rendered({"review_arm": _review_arm(enabled=False)})
    assert "rd_active_lanes" not in rendered({"active_lanes": None})
    assert "rd_active_lanes 0" in rendered({"active_lanes": {}})
    assert "rd_fleet_merges_1h" not in rendered({"merges_1h": None})
    text = rendered({"active_lanes": {"Runner_Dashboard": 3}, "merges_1h": {"Tools": 7, "Runner_Dashboard": 0}})
    assert '# TYPE rd_active_lanes gauge\nrd_active_lanes{repo="Runner_Dashboard"} 3' in text
    assert 'rd_fleet_merges_1h{repo="Tools"} 7' in text
    assert 'rd_fleet_merges_1h{repo="Runner_Dashboard"} 0' in text


def test_collect_pulls_lanes_casefolded_from_hub_sessions(monkeypatch) -> None:
    import coordination.hub_sessions as hub_sessions

    rows = [
        {"session": "s1", "repo": "Runner_Dashboard"},
        {"session": "s2", "repo": "runner_dashboard"},
        {"session": "s3"},
    ]
    monkeypatch.setattr(hub_sessions, "list_sessions", lambda: rows)
    assert metrics_router._active_lane_counts() == {"runner_dashboard": 2, "unassigned": 1}


def test_collect_merges_1h_and_failure_degradation(monkeypatch) -> None:
    def fake_get(key: str, ttl: float):
        if ttl != metrics_router._MERGES_CACHE_MAX_AGE_S:
            raise AssertionError(f"stale-tolerant read expected, got ttl={ttl}")
        if key.endswith("Runner_Dashboard:15"):
            return {"windows": {"1h": {"merge_count": 3}}}
        return None  # no cached snapshot or no count: repo omitted

    monkeypatch.setattr("cache_utils.cache_get", fake_get)
    assert metrics_router._merges_1h_by_repo() == {"Runner_Dashboard": 3}

    def boom(*a: object, **k: object) -> dict[str, object]:
        raise RuntimeError("unavailable")

    monkeypatch.setattr("cache_utils.cache_get", boom)
    assert metrics_router._merges_1h_by_repo() is None
    import staff.review_arm.runtime as runtime

    monkeypatch.setattr(runtime, "status", boom)
    assert metrics_router._review_arm_status() is None


def test_registry_node_without_disk_reading_is_unknown_not_full(monkeypatch) -> None:
    """#4773: a machine with no disk telemetry is unknown, never an empty disk."""
    import cache_utils
    from fleet_status_cache import fleet_status_cache_key
    from staff import fleet as staff_fleet

    reading = 500_000_000_000

    def fake_get(key: str, max_age_seconds: float = 3600.0) -> Any:
        if key == fleet_status_cache_key(exclude_pools=True):
            return {"node-on": {"status": "online", "disk": {"free_bytes": reading}}}
        return {}

    monkeypatch.setattr(staff_fleet, "local_board", lambda runner: {})
    monkeypatch.setattr("machine_registry.load_machine_registry", lambda: {"machines": [{"name": "node-off"}]})
    monkeypatch.setattr(cache_utils, "cache_get", fake_get)
    monkeypatch.setattr(cache_utils, "cache_set", lambda key, value: None)

    snap = metrics_router.collect_metrics_snapshot()
    assert snap["nodes"]["node-off"]["disk_free_bytes"] is None
    rows = {row["host"]: row for row in snap["watchdog_rows"]}
    assert rows["node-off"]["disk_below_floor"] is False
    assert rows["node-off"]["disk_alert"] is False
    assert rows["node-on"]["disk_alert"] is False

    text = metrics_router.render_prometheus_text(snap)
    assert 'rd_node_disk_free_bytes{node="node-off"}' not in text
    assert f'rd_node_disk_free_bytes{{node="node-on"}} {reading}' in text
