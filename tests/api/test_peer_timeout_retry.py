"""One slow peer read must not erase a healthy pool or staff board (#5489)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from routers import fleet

from staff import fleet as staff

pytestmark = pytest.mark.asyncio
_PEER = {"name": "peer", "url": "https://peer.invalid"}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet, "_LAST_GOOD_PEER_METRICS", {})
    monkeypatch.setattr(staff, "_LAST_GOOD_PEER_BOARD", {})


@pytest.mark.parametrize("local", [True, False])
async def test_pool_recovers_capacity_on_second_sample(monkeypatch: pytest.MonkeyPatch, local: bool) -> None:
    metrics = {"runner_capacity": {"installed_runners": 4}}
    response = httpx.Response(200, json=metrics if local else {"peer": metrics})
    get = AsyncMock(side_effect=[httpx.ReadTimeout("slow"), response])
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(fleet, "fleet_auth_headers", lambda: {"X-Test": "present"})
    urls = frozenset({_PEER["url"]}) if local else frozenset()

    assert await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=urls) == {"peer": metrics}
    assert get.await_count == 2
    first, second = get.await_args_list
    assert first.args == second.args
    assert first.kwargs["headers"] == second.kwargs["headers"] == {"X-Test": "present"}


@pytest.mark.parametrize("code", [401, 403, 500])
async def test_http_response_is_not_a_timeout(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    get = AsyncMock(return_value=httpx.Response(code))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    row = (await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=frozenset()))["peer"]
    assert row["offline_reason"] == ("auth" if code != 500 else "error")
    get.assert_awaited_once()


async def test_two_timeouts_are_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    get = AsyncMock(side_effect=httpx.ConnectTimeout("slow"))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    row = (await fleet._fetch_peer_pool(_PEER, local_dashboard_urls=frozenset()))["peer"]
    assert row["offline_reason"] == "timeout"
    assert get.await_count == 2


async def test_second_board_read_replaces_stale_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    get = AsyncMock(side_effect=[{"running": []}, TimeoutError(), {"running": [{"id": "new"}]}])
    monkeypatch.setattr(staff, "get_json", get)
    await staff.fetch_peer_board(**_PEER)
    _, board = await staff.fetch_peer_board(**_PEER)
    assert board == {"status": "online", "running": [{"id": "new"}]}
    assert get.await_count == 3
    assert get.await_args_list[1] == get.await_args_list[2]


async def test_board_cancellation_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    get = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(staff, "get_json", get)
    with pytest.raises(asyncio.CancelledError):
        await staff.fetch_peer_board(**_PEER)
    get.assert_awaited_once()


async def test_board_auth_refusal_after_timeout_cannot_reuse_stale_board(monkeypatch: pytest.MonkeyPatch) -> None:
    request = httpx.Request("GET", _PEER["url"])
    denied = httpx.HTTPStatusError("forbidden", request=request, response=httpx.Response(403))
    get = AsyncMock(side_effect=[{"running": []}, httpx.ReadTimeout("slow"), denied])
    monkeypatch.setattr(staff, "get_json", get)
    await staff.fetch_peer_board(**_PEER)
    _, board = await staff.fetch_peer_board(**_PEER)
    assert board["status"] == "offline"
    assert "running" not in board
    assert get.await_count == 3
