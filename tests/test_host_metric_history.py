"""Bounded, persisted per-host CPU/RAM/disk history for sparklines (#5220)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _record(at: datetime, cpu: float | None = 10.0, ram: float | None = 20.0, disk: float | None = 30.0) -> dict:
    return {
        "timestamp": at.isoformat(),
        "cpu": {"percent": cpu},
        "memory": {"percent": ram},
        "disk": {"percent": disk},
    }


def _history(path: Path, *, window_s: float = 300.0, interval_s: float = 60.0) -> Any:
    from host_metric_history import HostMetricHistory

    return HostMetricHistory(path, window_s=window_s, interval_s=interval_s)


def test_window_bounds_samples_per_host_and_keeps_sample_timestamps(tmp_path: Path) -> None:
    history = _history(tmp_path / "h.json")
    for minute in range(20):
        at = T0 + timedelta(minutes=minute)
        history.observe({"node-a": _record(at, cpu=float(minute)), "node-b": _record(at)}, now=at)

    hosts = history.snapshot(now=T0 + timedelta(minutes=19))
    assert set(hosts) == {"node-a", "node-b"}
    assert [s["cpu_percent"] for s in hosts["node-a"]] == [14.0, 15.0, 16.0, 17.0, 18.0, 19.0]
    assert hosts["node-a"][-1] == {
        "sampled_at": "2026-12-01T12:19:00Z",
        "cpu_percent": 19.0,
        "ram_percent": 20.0,
        "disk_percent": 30.0,
    }


def test_rapid_or_repeated_polls_do_not_add_samples(tmp_path: Path) -> None:
    history = _history(tmp_path / "h.json")
    for seconds in (0, 0, 10, 59.9, 60):
        at = T0 + timedelta(seconds=seconds)
        history.observe({"node-a": _record(at)}, now=at)
    # 59.9 s is one interval with timer jitter; 60 s is then too close to it.
    assert len(history.snapshot(now=T0 + timedelta(seconds=60))["node-a"]) == 2


def test_history_survives_restart_and_expires_silent_hosts(tmp_path: Path) -> None:
    path = tmp_path / "h.json"
    _history(path).observe({"node-a": _record(T0)}, now=T0)

    reopened = _history(path)
    assert len(reopened.snapshot(now=T0)["node-a"]) == 1
    later = T0 + timedelta(hours=1)
    reopened.observe({"node-b": _record(later)}, now=later)
    assert set(json.loads(path.read_text(encoding="utf-8"))["hosts"]) == {"node-b"}


def test_unknown_readings_are_gaps_never_zero(tmp_path: Path) -> None:
    history = _history(tmp_path / "h.json")
    history.observe(
        {
            "_cache_stale": True,
            "offline": {"status": "offline"},
            "no-time": {"cpu": {"percent": 5.0}},
            "all-unknown": _record(T0, None, None, None),
            "partial": _record(T0, None, float("nan"), 30.0),
        },
        now=T0,
    )
    hosts = history.snapshot(now=T0)
    assert set(hosts) == {"partial"}
    assert hosts["partial"][0]["cpu_percent"] is None
    assert hosts["partial"][0]["ram_percent"] is None


def test_fast_host_clock_cannot_block_later_samples(tmp_path: Path) -> None:
    history = _history(tmp_path / "h.json")
    history.observe({"node-a": _record(T0 + timedelta(days=1))}, now=T0)
    later = T0 + timedelta(minutes=1)
    history.observe({"node-a": _record(later)}, now=later)
    assert [s["sampled_at"] for s in history.snapshot(now=later)["node-a"]] == [
        "2026-12-01T12:00:00Z",
        "2026-12-01T12:01:00Z",
    ]


@pytest.mark.parametrize("content", ["{not json", "[]", '{"hosts": {"node-a": [{"sampled_at": 3}, 7]}}'])
def test_corrupt_file_starts_empty(tmp_path: Path, content: str) -> None:
    path = tmp_path / "h.json"
    path.write_text(content, encoding="utf-8")
    assert _history(path).snapshot(now=T0) == {}


@pytest.mark.parametrize(("window_s", "interval_s"), [(0, 60), (60, 0), (30, 60), (float("nan"), 60), (1e9, 1)])
def test_invalid_bounds_are_rejected(tmp_path: Path, window_s: float, interval_s: float) -> None:
    with pytest.raises(ValueError):
        _history(tmp_path / "h.json", window_s=window_s, interval_s=interval_s)


def test_fleet_collection_feeds_the_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import host_metric_history
    from identity import require_fleet_peer
    from routers import fleet

    history = _history(tmp_path / "h.json")
    monkeypatch.setattr(host_metric_history, "get_history", lambda: history)
    now = datetime.now(UTC)

    async def local_metrics() -> dict:
        return _record(now, cpu=42.0)

    monkeypatch.setattr(fleet, "local_system_metrics_snapshot", local_metrics)
    monkeypatch.setattr(fleet, "load_machine_registry", lambda: {})
    monkeypatch.setattr(fleet, "derive_pool_topology", lambda *_a, **_k: ("node-a", []))
    monkeypatch.setattr(fleet, "should_proxy_fleet_to_hub", lambda _r: False)
    asyncio.run(fleet._collect_fleet_status(exclude_pools=True))

    app = FastAPI()
    app.include_router(fleet.router)
    app.dependency_overrides[require_fleet_peer] = lambda: "test"
    client = TestClient(app)
    body = client.get("/api/fleet/host-history").json()
    assert body["window_seconds"] == 300.0
    assert body["interval_seconds"] == 60.0
    [sample] = body["hosts"]["node-a"]
    assert sample["cpu_percent"] == 42.0
    assert datetime.fromisoformat(sample["sampled_at"]) == now
    assert client.get("/api/fleet/host-history", params={"host": "other"}).json()["hosts"] == {}
