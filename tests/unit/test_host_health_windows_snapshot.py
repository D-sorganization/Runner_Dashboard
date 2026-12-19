"""Gauge agrees with the published Windows memory block when the cache read disagrees (#5166).

``get_system_metrics_snapshot`` builds ``memory`` from ``_windows_host_resource_snapshot``,
which memoises ``windows_host_from_cache`` for up to 60 s, while the gauge re-reads the
cache through ``CachedHostMetricsProvider``. When the latest probe sample lacks the
Windows block (PowerShell timeout) or the cache just crossed the stale threshold, the
two reads disagree: ``memory.source == "windows-host"`` with a real percent, but the
gauge reports ``memory_percent=None``. The gauge must publish the same Windows-sourced
figure, never WSL VM memory, and must reject bools, NaN and out-of-range values.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

import host_health  # noqa: E402


class _Provider:
    def __init__(self, view: dict[str, Any] | None) -> None:
        self._view = view

    def read_cached(self, host: str) -> dict[str, Any] | None:  # noqa: ARG002
        return self._view


_DEGRADED = {
    "status": "degraded",
    "source": "cache",
    "reason": "windows host metrics missing from fresh cache (probe failed or incomplete)",
    "cpu": {"percent": None},
    "memory": {"percent": None, "windows_percent": None},
}
_STALE = {"status": "unknown", "source": "cache", "cache_status": "stale"}


def _capacity() -> dict[str, Any]:
    return {
        "max_runners": 8,
        "state": {"desired": 4, "online": 4, "busy": 0},
        "schedule": {"timezone": "UTC", "default_count": 4, "schedules": []},
    }


def _wsl_system(mem: Any = 68.0, cpu: Any = 30.0, *, mem_source: str | None = "windows-host") -> dict[str, Any]:
    return {
        "cpu": {"percent": cpu, "host_source": "windows-host"},
        "memory": {"percent": mem, "source": mem_source, "wsl_percent": 12.0},
        "host_metrics_cache": {"status": "fresh", "windows_memory_percent": mem},
        "runner_capacity": _capacity(),
    }


@pytest.mark.parametrize("view", [_DEGRADED, _STALE], ids=["degraded", "stale"])
def test_wsl_gauge_reports_published_windows_memory(monkeypatch: pytest.MonkeyPatch, view: dict[str, Any]) -> None:
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _Provider(view))
    gauge = host_health.build_host_health_gauge("node-b", _wsl_system())
    assert gauge["memory_percent"] == pytest.approx(68.0)
    assert gauge["cpu_percent"] == pytest.approx(30.0)
    assert gauge["metrics_source"] == "windows-host-snapshot"
    assert gauge["level"] == "green"


def test_wsl_gauge_level_follows_windows_memory_pressure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _Provider(_DEGRADED))
    gauge = host_health.build_host_health_gauge("node-b", _wsl_system(mem=93.0))
    assert gauge["memory_percent"] == pytest.approx(93.0)
    assert gauge["level"] == "red"


def test_wsl_gauge_memory_only_when_cpu_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _Provider(_DEGRADED))
    system = _wsl_system()
    system["cpu"] = {"percent": None, "host_source": "unknown"}
    gauge = host_health.build_host_health_gauge("node-b", system)
    assert gauge["memory_percent"] == pytest.approx(68.0)
    assert gauge["cpu_percent"] is None
    assert gauge["metrics_source"] == "windows-host-snapshot"
    assert gauge["level"] == "amber"


def test_wsl_gauge_cpu_only_when_memory_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _Provider(_DEGRADED))
    gauge = host_health.build_host_health_gauge("node-b", _wsl_system(mem=None))
    assert gauge["memory_percent"] is None
    assert gauge["cpu_percent"] == pytest.approx(30.0)
    assert gauge["metrics_source"] == "windows-host-snapshot"
    assert gauge["level"] == "amber"


@pytest.mark.parametrize("mem_source", ["wsl", "unknown", "", None])
def test_wsl_vm_or_unknown_memory_never_used(monkeypatch: pytest.MonkeyPatch, mem_source: str | None) -> None:
    """#5164 kept WSL hosts unknown on purpose: WSL VM memory is not Windows memory."""
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _Provider(_DEGRADED))
    system = _wsl_system(mem_source=mem_source)
    system["cpu"] = {"percent": 30.0}
    gauge = host_health.build_host_health_gauge("node-b", system)
    assert gauge["memory_percent"] is None
    assert gauge["cpu_percent"] is None
    assert gauge["metrics_source"] == "cache"
    assert gauge["level"] == "amber"


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -1.0, 100.5, "68", None])
def test_invalid_windows_memory_percent_stays_unknown(monkeypatch: pytest.MonkeyPatch, bad: Any) -> None:
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _Provider(_DEGRADED))
    gauge = host_health.build_host_health_gauge("node-b", _wsl_system(mem=bad, cpu=bad))
    assert gauge["memory_percent"] is None
    assert gauge["cpu_percent"] is None
    assert gauge["level"] == "amber"


@pytest.mark.parametrize("bad", [True, math.nan, -3.0, 250.0])
def test_metric_percent_rejects_bool_nan_and_out_of_range(bad: Any) -> None:
    assert host_health._metric_percent({"memory": {"percent": bad}}, "memory") is None


@pytest.mark.parametrize("good", [0, 0.0, 68, 68.0, 100])
def test_metric_percent_accepts_valid_range(good: Any) -> None:
    assert host_health._metric_percent({"memory": {"percent": good}}, "memory") == pytest.approx(float(good))


def test_stub_provider_bool_cpu_not_read_as_one_percent() -> None:
    """``isinstance(True, int)`` must not turn a bool into 1 % CPU on the system path."""
    system = {"cpu": {"percent": True}, "memory": {"percent": 20.0}, "runner_capacity": _capacity()}
    gauge = host_health.build_host_health_gauge("node-without-cache", system)
    assert gauge["cpu_percent"] is None
    assert gauge["memory_percent"] == pytest.approx(20.0)


def test_fresh_trusted_cache_still_wins_over_system(monkeypatch: pytest.MonkeyPatch) -> None:
    view = {"status": "ok", "source": "cache", "cpu": {"percent": 11.0}, "memory": {"percent": 55.0}}
    monkeypatch.setattr(host_health, "get_host_metrics_provider", lambda: _Provider(view))
    gauge = host_health.build_host_health_gauge("node-b", _wsl_system())
    assert gauge["memory_percent"] == pytest.approx(55.0)
    assert gauge["cpu_percent"] == pytest.approx(11.0)
    assert gauge["metrics_source"] == "cache"
