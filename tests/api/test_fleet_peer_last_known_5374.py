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
