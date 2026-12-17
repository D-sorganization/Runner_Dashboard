"""Tests for native-Linux fallback and unknown-telemetry honesty in host_health (#5163)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import host_health  # noqa: E402


class _UntrustedCacheProvider:
    def read_cached(self, host: str) -> dict[str, Any] | None:  # noqa: ARG002
        return {"source": "cache", "status": "unknown", "reason": "cache file missing or unreadable"}


def test_native_linux_falls_back_to_system_metrics_when_cache_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _UntrustedCacheProvider())
    system = {
        "cpu": {"percent": 20.6},
        "memory": {"percent": 23.8, "source": "linux"},
        "runner_capacity": {"max_runners": 2, "state": {"desired": 0, "online": 0, "busy": 0}},
    }

    gauge = host_health.build_host_health_gauge("node-c", system)

    assert gauge["cpu_percent"] == pytest.approx(20.6)
    assert gauge["memory_percent"] == pytest.approx(23.8)
    assert gauge["metrics_source"] == "system"
    assert gauge["level"] == "green"


def test_wsl_host_stays_unknown_amber_when_cache_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _UntrustedCacheProvider())
    system = {
        "cpu": {"percent": 12.0},
        "memory": {"percent": 7.1, "source": "wsl"},
        "runner_capacity": {"max_runners": 4, "state": {"desired": 4, "online": 4, "busy": 1}},
    }

    gauge = host_health.build_host_health_gauge("node-b", system)

    assert gauge["cpu_percent"] is None
    assert gauge["memory_percent"] is None
    assert gauge["metrics_source"] == "cache"
    assert gauge["level"] == "amber"


def test_unknown_cpu_and_memory_never_report_green() -> None:
    assert host_health._pick_level(None, None, busy=0, online=2, desired=2) == "amber"
    assert host_health._pick_level(None, None, busy=4, online=4, desired=4) == "red"


def test_read_cli_inventory_summary_fresh_stale_incomplete_and_missing(tmp_path: Path) -> None:
    import json
    from datetime import UTC, datetime

    now = datetime(2026, 12, 16, 9, 5, 0, tzinfo=UTC)
    missing = host_health.read_cli_inventory_summary(snapshot_path=tmp_path / "missing.json", now=now)
    assert missing["available"] is False
    assert missing["reason"] == "snapshot_missing"

    snap = tmp_path / "fleet-cli-inventory-last.json"
    snap.write_text(
        json.dumps(
            {
                "checked_at": "2026-12-16T09:00:00+00:00",
                "complete": True,
                "by_host": {"hub-a": 2, "node-c": 0},
                "host_caps": {"hub-a": 12, "node-c": 4},
                "active": [{"session_id": "secret-work", "focus": "do-not-leak"}],
            }
        ),
        encoding="utf-8",
    )
    fresh = host_health.read_cli_inventory_summary(snapshot_path=snap, now=now)
    assert fresh["available"] is True
    assert fresh["complete"] is True
    assert fresh["stale"] is False
    assert fresh["age_seconds"] == 300
    assert fresh["by_host"] == {"hub-a": 2, "node-c": 0}
    assert "active" not in fresh

    stale = host_health.read_cli_inventory_summary(snapshot_path=snap, stale_after_s=120, now=now)
    assert stale["stale"] is True
    assert stale["reason"] == "snapshot_stale"

    snap.write_text(
        json.dumps({"checked_at": "2026-12-16T09:00:00+00:00", "complete": False, "by_host": {"hub-a": 2}}),
        encoding="utf-8",
    )
    incomplete = host_health.read_cli_inventory_summary(snapshot_path=snap, now=now)
    assert incomplete["complete"] is False
    assert incomplete["reason"] == "snapshot_incomplete"


def test_compact_fleet_node_preserves_capacity_fields_and_drops_heavy_blocks() -> None:
    from routers.orchestration_node_routes import _compact_fleet_node

    node = {
        "name": "node-c",
        "online": True,
        "last_seen": "2026-12-16T09:00:00Z",
        "offline_reason": None,
        "system": {
            "hostname": "node-c",
            "timestamp": "2026-12-16T09:00:00Z",
            "uptime_seconds": 1000,
            "cpu": {"percent": 14.9},
            "memory": {"percent": 24.1, "source": "linux"},
            "io_pressure": {"some": {"avg60": 1.48}},
            "gpu": {},
            "hardware_specs": {"gpu_count": 0, "cpu_model": "x86_64"},
            "host_health": {"level": "green", "busy": 0, "online": 0, "cap": 2},
            "host_metrics_cache": {"status": "unknown"},
            "cli_sessions": {"manual": 1, "status": "ok", "source": "linux-proc"},
            "runner_capacity": {"max_runners": 2, "schedules": []},
            "disk": {"path": "/", "total_gb": 233.2},
            "network": {"bytes_sent": 123},
            "runner_processes": [{"runner_num": 1}],
        },
    }
    compact = _compact_fleet_node(node)
    sys_block = compact["system"]
    assert sys_block["io_pressure"] == {"some": {"avg60": 1.48}}
    assert sys_block["hardware_specs"] == {"gpu_count": 0}
    assert sys_block["host_health"]["level"] == "green"
    assert sys_block["runner_capacity"] == {"max_runners": 2}
    assert sys_block["cli_sessions"] == {"manual": 1, "status": "ok", "source": "linux-proc"}
    assert "disk" not in sys_block
    assert "network" not in sys_block
    assert "runner_processes" not in sys_block
