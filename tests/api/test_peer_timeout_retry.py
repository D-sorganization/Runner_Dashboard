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
_BOARD_ARGS = (_PEER["name"], _PEER["url"])


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet, "_LAST_GOOD_PEER_METRICS", {})
    monkeypatch.setattr(staff, "_LAST_GOOD_PEER_BOARD", {})


@pytest.mark.parametrize("local", [True, False])
async def test_pool_recovers_capacity_on_second_sample(monkeypatch: pytest.MonkeyPatch, local: bool) -> None:
    metrics: dict[str, object] = {"runner_capacity": {"installed_runners": 4}}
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
    await staff.fetch_peer_board(*_BOARD_ARGS)
    _, board = await staff.fetch_peer_board(*_BOARD_ARGS)
    assert board == {"status": "online", "running": [{"id": "new"}]}
    assert get.await_count == 3
    assert get.await_args_list[1] == get.await_args_list[2]


async def test_board_cancellation_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    get = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(staff, "get_json", get)
    with pytest.raises(asyncio.CancelledError):
        await staff.fetch_peer_board(*_BOARD_ARGS)
    get.assert_awaited_once()


@pytest.mark.parametrize("code", [401, 403])
async def test_board_auth_refusal_invalidates_stale_board(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    request = httpx.Request("GET", _PEER["url"])
    denied = httpx.HTTPStatusError("forbidden", request=request, response=httpx.Response(code))
    fresh = {"running": [{"id": "new"}]}
    replies = [{"running": []}, httpx.ReadTimeout("slow"), denied, TimeoutError(), TimeoutError(), fresh]
    get = AsyncMock(side_effect=replies)
    monkeypatch.setattr(staff, "get_json", get)
    await staff.fetch_peer_board(*_BOARD_ARGS)
    _, board = await staff.fetch_peer_board(*_BOARD_ARGS)
    assert board["status"] == "offline"
    assert "running" not in board
    assert get.await_count == 3
    _, later = await staff.fetch_peer_board(*_BOARD_ARGS)
    assert later["status"] == "offline" and "running" not in later
    _, recovered = await staff.fetch_peer_board(*_BOARD_ARGS)
    assert recovered == {"status": "online", "running": [{"id": "new"}]}


@pytest.mark.parametrize("slow", ["health", "system"])
@pytest.mark.parametrize("recovers", [True, False])
async def test_live_node_confirms_only_the_timed_out_endpoint(
    monkeypatch: pytest.MonkeyPatch, slow: str, recovers: bool
) -> None:
    import server

    calls = {"health": 0, "system": 0}
    payloads = {"health": {"status": "healthy"}, "system": {"workload_capacity": {"slots": 4}}}

    async def get(_client: httpx.AsyncClient, url: str) -> httpx.Response:
        endpoint = url.rsplit("/", 1)[-1]
        calls[endpoint] += 1
        if endpoint == slow and (not recovers or calls[endpoint] == 1):
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json=payloads[endpoint])

    monkeypatch.setattr(server, "FLEET_NODES", {"peer": _PEER["url"]})
    monkeypatch.setattr(server._system_router, "get_system_metrics", AsyncMock(return_value={}))
    monkeypatch.setattr(server._health_router, "_health_impl", AsyncMock(return_value={}))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)

    _, remote = await server._collect_live_fleet_nodes()

    if recovers:
        assert remote["online"] and remote["offline_reason"] is None
        assert remote["health"] == payloads["health"]
        assert remote["system"] == payloads["system"]
    elif slow == "system":
        assert remote["online"] and remote["offline_reason"] == "metrics_unavailable"
        assert remote["health"] == payloads["health"]
    else:
        assert not remote["online"] and remote["offline_reason"] == "computer_offline"
    assert calls == {"health": 1, "system": 1, slow: 2}


async def test_coordination_budget_leaves_time_to_confirm_a_slow_board(monkeypatch: pytest.MonkeyPatch) -> None:
    """The coordination fan-out has a shorter deadline than the ordinary staff board."""
    calls = 0

    async def get(url: str, headers: dict[str, str]) -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.Event().wait()
        return {"machine": "peer"}

    monkeypatch.setattr(staff, "get_json", get)
    monkeypatch.setattr(staff, "PEER_TIMEOUT_SECONDS", 15.0)
    boards, warnings = await staff.fetch_peer_boards_bounded({"peer": _PEER["url"]}, budget_seconds=1.0)

    assert calls == 2
    assert warnings == []
    assert boards == {"peer": {"machine": "peer", "status": "online"}}


def _direct_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet, "FLEET_NODES", {"peer": _PEER["url"]})
    monkeypatch.setattr(fleet, "load_machine_registry", lambda: {})
    monkeypatch.setattr(fleet, "derive_pool_topology", lambda *a, **kw: (None, []))
    monkeypatch.setattr(fleet, "local_system_metrics_snapshot", AsyncMock(return_value={}))
    monkeypatch.setattr(fleet, "_record_fleet_events", lambda _: None)
    monkeypatch.setattr(fleet.host_metric_history, "record_fleet_status", lambda _: None)
    monkeypatch.setattr(fleet, "_LAST_NODE_SUCCESS", {}, raising=False)


async def test_metrics_timeout_uses_local_liveness_when_health_stalls(monkeypatch: pytest.MonkeyPatch) -> None:
    import health
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(health.router)

    @app.get("/api/system")
    async def slow_metrics() -> None:
        raise httpx.ReadTimeout("slow metrics")

    async def stalled(*args: object, **kwargs: object) -> None:
        await asyncio.Event().wait()

    composite = AsyncMock(side_effect=stalled)
    monkeypatch.setattr(health, "_health_impl", composite)
    monkeypatch.setattr(health, "should_proxy_fleet_to_hub", lambda request: False)
    monkeypatch.setattr(health, "should_mark_hub_circuit_degraded", lambda request: False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        row = await asyncio.wait_for(fleet._read_node_status(client, _PEER["url"]), timeout=2)

    assert row["status"] == "online"
    assert row["metrics_stale"] and "runner_capacity" not in row
    composite.assert_not_awaited()


@pytest.mark.parametrize(
    "pressure",
    [
        {"disk": {"pressure": {"status": "critical"}}},
        {"host_volume": {"status": "critical"}},
        {"memory": {"percent": 99}},
    ],
)
async def test_last_success_and_pressure_require_fresh_metrics(monkeypatch: pytest.MonkeyPatch, pressure: dict) -> None:
    from fleet_events import classify_fleet_events, nodes_from_fleet_status

    _direct_peer(monkeypatch)
    clock = iter(("first", "second", "clear"))
    monkeypatch.setattr(fleet, "utc_now_iso", lambda: next(clock))
    slow, denied = httpx.ReadTimeout("slow"), httpx.Response(403)
    critical = httpx.Response(200, json={**pressure, "last_success_at": "peer-clock"})
    ok = httpx.Response(200, json={"status": "ok"})
    samples = [denied, critical, slow, slow, slow, critical, denied, slow, slow, ok, slow, slow]
    metrics = AsyncMock(side_effect=samples)

    async def get(_client: httpx.AsyncClient, url: str, **kwargs: object) -> httpx.Response:
        return ok if url.endswith("/livez") else await metrics()

    monkeypatch.setattr(httpx.AsyncClient, "get", get)

    async def read() -> dict:
        return (await fleet._collect_fleet_status(exclude_pools=False))["peer"]

    assert (await read())["last_success_at"] is None
    before, stale, after = await read(), await read(), await read()
    assert before["last_success_at"] == stale["last_success_at"] == "first"
    assert stale["metrics_stale"] and after["last_success_at"] == "second"
    a, b, c = [nodes_from_fleet_status({"peer": row}) for row in (before, stale, after)]
    assert not classify_fleet_events(a, b, ts=1) and not classify_fleet_events(b, c, ts=2)
    expected = fleet.resource_offline_reason(pressure)
    assert expected and expected.items() <= stale.items()
    offline = await read()
    assert offline["status"] == "offline" and offline["last_success_at"] == "second"
    monkeypatch.setattr(fleet, "FLEET_NODES", {"peer": "https://replacement.invalid"})
    replacement = await read()
    assert replacement["last_success_at"] is None and "offline_reason" not in replacement
    monkeypatch.setattr(fleet, "FLEET_NODES", {"peer": _PEER["url"]})
    assert (await read())["last_success_at"] == "clear"
    assert "offline_reason" not in await read()


@pytest.mark.parametrize(
    ("metrics", "health", "expected"),
    [
        ("slow", {"status": "ok"}, "online"),
        ("slow", {"status": "degraded"}, "offline"),
        ("slow", {"status": "offline"}, "offline"),
        ("slow", {}, "offline"),
        ("slow", None, "offline"),
        ("denied", {"status": "ok"}, "offline"),
        ("recovered", None, "online"),
        ("fast", None, "online"),
    ],
)
async def test_direct_status_confirms_liveness_without_inventing_metrics(
    monkeypatch: pytest.MonkeyPatch, metrics: str, health: dict[str, str] | None, expected: str
) -> None:
    calls = {"system": 0, "livez": 0}

    async def get(_client: httpx.AsyncClient, url: str, **kwargs: object) -> httpx.Response:
        endpoint = url.rsplit("/", 1)[-1]
        calls[endpoint] += 1
        if endpoint == "livez":
            if health is None:
                await asyncio.Event().wait()
            return httpx.Response(200, json=health)
        if metrics != "fast" and calls["system"] == 1:
            raise httpx.ReadTimeout("slow")
        if metrics == "slow":
            await asyncio.Event().wait()
        if metrics == "denied":
            return httpx.Response(403)
        return httpx.Response(200, json={"status": "online", "runner_capacity": {"installed_runners": 4}})

    _direct_peer(monkeypatch)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)

    rows = await asyncio.wait_for(fleet._collect_fleet_status(exclude_pools=False), timeout=2)
    row = rows["peer"]
    assert row["status"] == expected
    assert calls["system"] == (1 if metrics == "fast" else 2)
    if metrics == "fast":
        assert calls["livez"] == 0
    if metrics == "slow":
        assert calls["livez"] == 1
        assert "runner_capacity" not in row
        if expected == "online":
            assert row["metrics_stale"] and row["dashboard_reachable"]
            assert "offline_reason" not in row
        else:
            assert row["offline_reason"] == "timeout"
    elif metrics == "denied":
        assert row["offline_reason"] == "auth"
    else:
        assert row["runner_capacity"]["installed_runners"] == 4


@pytest.mark.parametrize("failover", [False, True])
async def test_auto_placement_waits_for_fresh_peer_capacity(monkeypatch: pytest.MonkeyPatch, failover: bool) -> None:
    from staff.failover_dispatch import pick_machine_for_chain
    from staff.provider_failover_config import FailoverStep

    idle = {"providers": {"codex": True}, "running": []}
    hub = {**idle, "machine": "hub", "running": [{"id": "busy"}]}
    get = AsyncMock(side_effect=[dict(idle), TimeoutError(), TimeoutError(), dict(idle)])
    monkeypatch.setattr(staff, "get_json", get)

    def pick(board: dict) -> str:
        if failover:
            return pick_machine_for_chain(board, (FailoverStep("codex"),), "hub")
        return staff.choose_machine(board, "codex", "hub")

    peers = {"peer": _PEER["url"]}
    assert pick(await staff.aggregate_board(hub, peers)) == "peer"
    cached = await staff.aggregate_board(hub, peers)
    assert "peer" in cached["online"] and cached["machines"]["peer"]["stale"]
    assert pick(cached) == "hub"
    assert pick(await staff.aggregate_board(hub, peers)) == "peer"
