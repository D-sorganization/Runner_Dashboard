"""A peer probe timeout keeps that peer's last-known-good metrics (#5374).

``_fetch_peer_pool`` used to answer a timeout with a bare ``{"status": "offline"}``
stub carrying no ``hostname``/``cpu``/``memory``/``runner_capacity``, so a healthy
host that missed one read looked absent rather than offline-with-last-known-data.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import routers.fleet as fleet  # noqa: E402

_PEER = {"name": "ControlTower-SSD", "url": "http://127.0.0.1:8321"}
_PAYLOAD = {
    "hostname": "ControlTower-SSD",
    "cpu": {"percent": 12.5},
    "memory": {"percent": 31.0},
    "runner_capacity": {"installed_runners": 8, "state": {"online": 2, "busy": 1}},
}


def _ok_client() -> object:
    class _Client:
        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_a: object) -> bool:
            return False

        async def get(self, *_a: object, **_k: object) -> object:
            class _Resp:
                status_code = 200

                def json(self) -> dict:
                    return {"ControlTower-SSD": dict(_PAYLOAD)}

            return _Resp()

    return _Client()


def _timeout_client() -> object:
    class _Client:
        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_a: object) -> bool:
            return False

        async def get(self, url: str, **_k: object) -> object:
            raise httpx.ReadTimeout("read timed out")

    return _Client()


@pytest.fixture(autouse=True)
def _fresh_peer_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet, "_LAST_GOOD_PEER_METRICS", {}, raising=False)


@pytest.mark.asyncio
async def test_success_path_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet.httpx, "AsyncClient", lambda *_a, **_k: _ok_client())

    result = await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=frozenset())

    assert result == {"ControlTower-SSD": _PAYLOAD}


@pytest.mark.asyncio
async def test_timeout_keeps_last_known_metrics_flagged_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet.httpx, "AsyncClient", lambda *_a, **_k: _ok_client())
    await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=frozenset())

    monkeypatch.setattr(fleet.httpx, "AsyncClient", lambda *_a, **_k: _timeout_client())
    result = await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=frozenset())

    row = result["ControlTower-SSD"]
    assert row["status"] == "offline"
    assert row["offline_reason"] == "timeout"
    assert row["metrics_stale"] is True
    assert row["hostname"] == "ControlTower-SSD"
    assert row["cpu"] == {"percent": 12.5}
    assert row["memory"] == {"percent": 31.0}
    assert row["runner_capacity"]["installed_runners"] == 8
    sampled = datetime.fromisoformat(str(row["_sampled_at"]).replace("Z", "+00:00"))
    assert sampled.tzinfo is not None


@pytest.mark.asyncio
async def test_expired_last_known_metrics_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet.httpx, "AsyncClient", lambda *_a, **_k: _ok_client())
    await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=frozenset())
    for record in fleet._LAST_GOOD_PEER_METRICS.values():
        record["sampled_at"] = (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    monkeypatch.setattr(fleet.httpx, "AsyncClient", lambda *_a, **_k: _timeout_client())
    result = await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=frozenset())

    row = result["ControlTower-SSD"]
    assert row["status"] == "offline"
    assert "hostname" not in row
    assert "runner_capacity" not in row
    assert "metrics_stale" not in row


@pytest.mark.asyncio
async def test_peer_that_never_answered_gets_the_empty_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet.httpx, "AsyncClient", lambda *_a, **_k: _timeout_client())

    result = await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=frozenset())

    assert sorted(result["ControlTower-SSD"]) == ["error", "offline_detail", "offline_reason", "status"]


def test_offline_replay_preserves_sample_time_stays_stale_and_never_pollutes_history(
    tmp_path: Path,
) -> None:
    from fleet_status_cache import with_host_telemetry_freshness
    from host_metric_history import HostMetricHistory

    # The replay window is measured against the wall clock, so the sample time must
    # be relative to now: a fixed instant ages out of ``MAX_PEER_LAST_KNOWN_AGE_S``.
    now = datetime.now(UTC)
    real_ts = (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    healthy = {**_PAYLOAD, "_sampled_at": real_ts}
    fleet._record_peer_success("ControlTower-SSD", {"HostA": healthy})
    # A subsequent peer 200 payload marking HostA offline must NOT overwrite cached metrics.
    fleet._record_peer_success(
        "ControlTower-SSD",
        {"HostA": {"status": "offline", "offline_reason": "timeout"}},
    )
    replayed = fleet._offline_peer_rows(
        "ControlTower-SSD", {"offline_reason": "timeout", "offline_detail": "timed out"}
    )
    assert replayed["HostA"]["cpu"] == {"percent": 12.5}
    assert replayed["HostA"]["_sampled_at"] == real_ts
    finalized = with_host_telemetry_freshness(replayed, now=now, stale_after_s=300.0)
    assert finalized["HostA"]["status"] == "offline"
    assert finalized["HostA"]["metrics_stale"] is True
    assert finalized["HostA"]["stale"] is True
    hist = HostMetricHistory(tmp_path / "hist.json", window_s=3600, interval_s=60)
    hist.observe(finalized, now=now)
    assert hist.snapshot(now=now) == {}


@pytest.mark.parametrize("raw_value", ["", "   ", "not-a-float", "nan", "inf", "-inf", "-1"])
def test_parse_peer_last_known_age_falls_back_to_default(raw_value: str) -> None:
    assert fleet._parse_peer_last_known_age_s(raw_value) == 600.0


def test_parse_peer_last_known_age_accepts_valid_values() -> None:
    assert fleet._parse_peer_last_known_age_s(None) == 600.0
    assert fleet._parse_peer_last_known_age_s("120") == 120.0
    assert fleet._parse_peer_last_known_age_s(" 0 ") == 0.0


def test_blank_peer_last_known_env_does_not_break_fleet_import() -> None:
    import os
    import subprocess

    env = {**os.environ, "RUNNER_DASHBOARD_PEER_LAST_KNOWN_S": ""}
    probe = (
        f"import sys; sys.path.insert(0, {str(_BACKEND)!r}); "
        "import routers.fleet as fleet; "
        "assert fleet.MAX_PEER_LAST_KNOWN_AGE_S == 600.0, fleet.MAX_PEER_LAST_KNOWN_AGE_S"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
