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

    gauge = host_health.build_host_health_gauge("Brick", system)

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

    gauge = host_health.build_host_health_gauge("OGLaptop", system)

    assert gauge["cpu_percent"] is None
    assert gauge["memory_percent"] is None
    assert gauge["metrics_source"] == "cache"
    assert gauge["level"] == "amber"


def test_unknown_cpu_and_memory_never_report_green() -> None:
    assert host_health._pick_level(None, None, busy=0, online=2, desired=2) == "amber"
    assert host_health._pick_level(None, None, busy=4, online=4, desired=4) == "red"
