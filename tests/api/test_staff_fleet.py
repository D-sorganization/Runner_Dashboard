"""Hub fan-out board, summary and machine targeting (issues #1195 / #1197).

No network: ``staff.fleet.get_json`` / ``post_json`` are replaced with fakes and
``peer_nodes`` is monkeypatched, so the merge, placement and forwarding logic is
exercised deterministically.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from staff import adapters as adapters_mod
from staff import fleet as fleet_mod
from staff import runner as runner_mod
from staff import runner_registry
from staff import store as store_mod

_XHR = {"X-Requested-With": "XMLHttpRequest"}


def _board(machine: str, running: int = 0, queued: int = 0, providers: dict[str, bool] | None = None) -> dict:
    return {
        "machine": machine,
        "running": [{"id": f"{machine}-r{i}", "role": "x", "status": "running"} for i in range(running)],
        "queued": [{"id": f"{machine}-q{i}", "role": "x", "status": "queued"} for i in range(queued)],
        "recent": [],
        "spend_today_usd": {"claude": 1.0, "total": 1.0},
        "providers": providers if providers is not None else {"claude": True, "codex": False},
    }


# ── pure fleet helpers ───────────────────────────────────────────────────
@pytest.mark.unit
def test_resolve_machine_handles_local_aliases_case_and_unknown() -> None:
    peers = {"node-b": "http://og:8321", "node-a": "http://ct:8321"}
    assert fleet_mod.resolve_machine("local", "hub-a", peers) == "local"
    assert fleet_mod.resolve_machine("hub-a", "hub-a", peers) == "local"
    assert fleet_mod.resolve_machine("node-b", "hub-a", peers) == "node-b"
    assert fleet_mod.resolve_machine("Mars", "hub-a", peers) is None


@pytest.mark.unit
def test_choose_machine_prefers_least_loaded_with_provider_and_ties_to_local() -> None:
    board = {
        "machines": {
            "Desk": {**_board("Desk", running=1), "status": "online"},
            "OG": {**_board("OG", running=0, providers={"claude": True}), "status": "online"},
            "CT": {**_board("CT", running=0, providers={"claude": False, "codex": True}), "status": "online"},
            "Dead": {"status": "offline"},
        }
    }
    assert fleet_mod.choose_machine(board, "claude", "Desk") == "OG"
    assert fleet_mod.choose_machine(board, "codex", "Desk") == "CT"
    board["machines"]["OG"]["running"] = board["machines"]["Desk"]["running"]
    assert fleet_mod.choose_machine(board, "claude", "Desk") == "OG"  # equal load → peer over hub (#4357)
    assert fleet_mod.choose_machine(board, "gemini", "Desk") == "Desk"  # nothing qualifies → local


@pytest.mark.unit
def test_scheduler_watchdog_alerts_when_no_host_running() -> None:
    machines = {
        "hub-a": {
            "status": "online",
            "scheduler": {"enabled": True, "running": False, "roles": [], "tick_seconds": 30},
        },
        "node-b": {
            "status": "online",
            "scheduler": {"enabled": True, "running": False, "roles": [], "tick_seconds": 30},
        },
    }
    alerts = fleet_mod.scheduler_watchdog_alerts(machines, now=datetime.now(UTC))
    assert len(alerts) == 1
    assert alerts[0]["key"] == "no-running-scheduler"


@pytest.mark.unit
def test_scheduler_watchdog_alerts_when_next_fire_stale() -> None:
    stale = (datetime.now(UTC) - timedelta(minutes=3)).isoformat()
    machines = {
        "hub-a": {
            "status": "online",
            "scheduler": {
                "enabled": True,
                "running": True,
                "tick_seconds": 30,
                "roles": [{"role": "issue-remediator", "enabled": True, "next_fire": stale}],
            },
        }
    }
    alerts = fleet_mod.scheduler_watchdog_alerts(machines, now=datetime.now(UTC))
    assert len(alerts) == 1
    assert alerts[0]["key"].startswith("stale-next-fire:hub-a:issue-remediator")


@pytest.mark.unit
async def test_aggregate_board_merges_online_peers_and_marks_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
        assert headers["X-Requested-With"] == "XMLHttpRequest"
        if "og:" in url:
            return _board("node-b", running=2, queued=1)
        raise ConnectionError("boom")

    monkeypatch.setattr(fleet_mod, "get_json", fake_get)
    merged = await fleet_mod.aggregate_board(
        _board("Desk", running=1), {"node-b": "http://og:8321", "node-a": "http://ct:8321"}
    )
    assert merged["hub"] == "Desk"
    assert merged["online"] == ["Desk", "node-b"] and merged["offline"] == ["node-a"]
    assert len(merged["running"]) == 3 and len(merged["queued"]) == 1
    assert merged["spend_today_usd"] == {"claude": 2.0, "total": 2.0}
    assert merged["machines"]["node-a"]["status"] == "offline"
    assert set(merged["providers"]) == {"Desk", "node-b"}


# ── routes ───────────────────────────────────────────────────────────────
def test_board_reports_rm_revision_and_roles_alias(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from routers import staff as staff_router

    expected = {"commit": "a" * 40, "status": "updated", "commit_age_seconds": 30, "check_age_seconds": 5}
    monkeypatch.setattr(staff_router, "source_status", lambda: expected)
    assert client.get("/api/staff/board?local=1").json()["rm_source"] == expected
    assert client.get("/api/staff/roles").json()["roles"] == client.get("/api/staff/roster").json()["roles"]


@pytest.fixture
def staff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[runner_mod.StaffRunner]:
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "runs.sqlite3"))
    monkeypatch.setenv("STAFF_ROLES_DIR", str(tmp_path / "no-roles"))
    monkeypatch.setenv("STAFF_WORKTREES_ROOT", str(tmp_path / "wt"))
    monkeypatch.setenv("STAFF_HOLDS_FILE", str(tmp_path / "holds.json"))
    script = tmp_path / "fake_cli.py"
    script.write_text('import sys; print(\'{"type": "result", "result": "ok"}\')\n', encoding="utf-8")
    fake = adapters_mod.ProviderAdapter(
        provider_id="claude",
        label="Fake claude",
        executable=sys.executable,
        argv=(str(script), "{prompt}"),
        json_lines=True,
    )
    adapters = {**adapters_mod.ADAPTERS, "claude": fake}
    store_mod.reset_store()
    runner_mod.reset_runner()
    r = runner_mod.StaffRunner(store=store_mod.RunStore(tmp_path / "runs.sqlite3"), adapters=adapters, machine="Desk")
    monkeypatch.setattr(runner_registry, "_runner", r)
    yield r
    store_mod.reset_store()
    runner_mod.reset_runner()


@pytest.fixture
def client(staff: runner_mod.StaffRunner) -> Iterator[TestClient]:
    from identity import Principal, require_fleet_peer, require_orchestrator_peer  # noqa: PLC0415
    from routers import staff as staff_router  # noqa: PLC0415
    from staff.dispatch_auth import require_staff_run_dispatch  # noqa: PLC0415

    app = FastAPI()
    app.include_router(staff_router.router)
    app.dependency_overrides[require_fleet_peer] = lambda: "test-peer"
    app.dependency_overrides[require_orchestrator_peer] = lambda: "test-orchestrator"
    app.dependency_overrides[require_staff_run_dispatch()] = lambda: Principal(
        id="test-dispatch", type="bot", name="Test Dispatch", roles=["admin"]
    )
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def peers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setenv("SESSION_SECRET", "test-peer-delegation")  # pragma: allowlist secret
    nodes = {"node-b": "http://og:8321"}
    monkeypatch.setattr(fleet_mod, "peer_nodes", lambda: nodes)

    async def fake_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
        return _board("node-b", running=0, providers={"claude": True})

    monkeypatch.setattr(fleet_mod, "get_json", fake_get)
    return nodes


@pytest.mark.unit
def test_board_is_local_without_peers_and_with_local_flag(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_mod, "peer_nodes", lambda: {})
    body = client.get("/api/staff/board").json()
    assert body["machine"] == "Desk" and "machines" not in body
    monkeypatch.setattr(fleet_mod, "peer_nodes", lambda: {"node-b": "http://og:8321"})
    assert "machines" not in client.get("/api/staff/board", params={"local": "true"}).json()


@pytest.mark.unit
def test_board_aggregates_with_peers(client: TestClient, peers: dict[str, str]) -> None:
    body = client.get("/api/staff/board").json()
    assert body["hub"] == "Desk"
    assert body["online"] == ["Desk", "node-b"]
    assert body["machines"]["node-b"]["status"] == "online"


@pytest.mark.unit
def test_summary_is_flat_and_complete(client: TestClient, peers: dict[str, str], staff: runner_mod.StaffRunner) -> None:
    rec = store_mod.RunRecord(
        id="run-bad", role="ad-hoc", provider="claude", model=None, machine="Desk", repo="Tools",
        target_kind="issue", target_ref="#7", prompt="x", status="failed", error="exit 3",
    )  # fmt: skip
    staff.store.create_run(rec)
    body = client.get("/api/staff/summary").json()
    for key in (
        "generated_at",
        "hub",
        "machines_online",
        "machines_offline",
        "in_flight",
        "recent_24h",
        "attention",
        "spend_today_usd",
        "providers",
        "holds",
        "liveness_alerts",
        "roles",
    ):
        assert key in body, key
    assert body["recent_24h"] == {"failed": 1}
    assert body["attention"][0]["id"] == "run-bad"
    assert body["holds"] == []
    assert any(r["name"] == "ad-hoc" for r in body["roles"])


@pytest.mark.unit
def test_dispatch_unknown_machine_is_422(client: TestClient, peers: dict[str, str]) -> None:
    resp = client.post("/api/staff/ad-hoc/run", json={"prompt": "x", "machine": "Mars", "dry_run": True}, headers=_XHR)
    assert resp.status_code == 422 and "unknown machine" in resp.json()["detail"]


@pytest.mark.unit
def test_dispatch_forwards_to_named_peer(
    client: TestClient, peers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    async def fake_post(url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        seen.update({"url": url, "body": body, "headers": headers})
        return 200, {"dry_run": True, "plan": {"provider": "claude"}, "machine": "node-b"}

    monkeypatch.setattr(fleet_mod, "post_json", fake_post)
    resp = client.post(
        "/api/staff/ad-hoc/run", json={"prompt": "hi", "machine": "node-b", "dry_run": True}, headers=_XHR
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["forwarded_to"] == "node-b"
    assert seen["url"] == "http://og:8321/api/staff/ad-hoc/run"
    assert seen["body"]["machine"] == "local" and seen["body"]["dry_run"] is True
    assert seen["headers"]["X-Requested-With"] == "XMLHttpRequest"


@pytest.mark.unit
def test_dispatch_auto_picks_idle_peer_and_falls_back_locally(
    client: TestClient, peers: dict[str, str], monkeypatch: pytest.MonkeyPatch, staff: runner_mod.StaffRunner
) -> None:
    # Local node has one running job; the peer is idle → auto forwards to the peer.
    busy = store_mod.RunRecord(
        id="run-busy", role="ad-hoc", provider="claude", model=None, machine="Desk", repo="",
        target_kind="prompt", target_ref="", prompt="x", status="running",
    )  # fmt: skip
    staff.store.create_run(busy)
    calls: list[str] = []

    async def fake_post(url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        calls.append(url)
        return 200, {"dry_run": True, "plan": {}, "machine": "node-b"}

    monkeypatch.setattr(fleet_mod, "post_json", fake_post)
    resp = client.post(
        "/api/staff/ad-hoc/run",
        json={"prompt": "hi", "provider": "claude", "machine": "auto", "dry_run": True},
        headers=_XHR,
    )
    assert resp.status_code == 200 and resp.json()["forwarded_to"] == "node-b"
    assert calls == ["http://og:8321/api/staff/ad-hoc/run"]

    # Peer unreachable → auto stays local (degraded fleet still runs work).
    async def dead_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
        raise ConnectionError("down")

    monkeypatch.setattr(fleet_mod, "get_json", dead_get)
    resp = client.post(
        "/api/staff/ad-hoc/run",
        json={"prompt": "hi", "provider": "claude", "machine": "auto", "dry_run": True},
        headers=_XHR,
    )
    assert resp.status_code == 200 and resp.json()["machine"] == "Desk" and "forwarded_to" not in resp.json()


@pytest.mark.unit
def test_forward_errors_map_to_503_and_4xx(
    client: TestClient, peers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dead_post(url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        raise ConnectionError("down")

    monkeypatch.setattr(fleet_mod, "post_json", dead_post)
    resp = client.post("/api/staff/ad-hoc/run", json={"prompt": "hi", "machine": "node-b"}, headers=_XHR)
    assert resp.status_code == 503

    async def rejecting_post(url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        return 422, {"detail": "role scoped elsewhere"}

    monkeypatch.setattr(fleet_mod, "post_json", rejecting_post)
    resp = client.post("/api/staff/ad-hoc/run", json={"prompt": "hi", "machine": "node-b"}, headers=_XHR)
    assert resp.status_code == 422 and resp.json()["detail"] == "role scoped elsewhere"


@pytest.mark.unit
def test_board_and_summary_satisfy_pydantic_response_models(
    client: TestClient, peers: dict[str, str], staff: runner_mod.StaffRunner
) -> None:
    from routers.staff import StaffBoardResponse, StaffSummaryResponse

    run1 = store_mod.RunRecord(
        id="run-spend-1",
        role="ad-hoc",
        provider="claude",
        model=None,
        machine="Desk",
        repo="Tools",
        target_kind="issue",
        target_ref="#1",
        prompt="x",
        status="succeeded",
        cost_usd=0.28,
    )
    run2 = store_mod.RunRecord(
        id="run-spend-2",
        role="ad-hoc",
        provider="codex",
        model=None,
        machine="Desk",
        repo="Tools",
        target_kind="issue",
        target_ref="#2",
        prompt="y",
        status="succeeded",
        cost_usd=0.32,
    )
    staff.store.create_run(run1)
    staff.store.create_run(run2)

    # 1. Local board
    board_local = client.get("/api/staff/board", params={"local": "true"}).json()
    validated_board_local = StaffBoardResponse.model_validate(board_local)
    assert validated_board_local.spend_today_usd["claude"] == 0.28
    assert validated_board_local.spend_today_usd["codex"] == 0.32
    assert validated_board_local.spend_today_usd["total"] == 0.60

    # 2. Aggregated board
    board_agg = client.get("/api/staff/board").json()
    validated_board_agg = StaffBoardResponse.model_validate(board_agg)
    assert "total" in validated_board_agg.spend_today_usd

    # 3. Summary
    summary = client.get("/api/staff/summary").json()
    validated_summary = StaffSummaryResponse.model_validate(summary)
    assert validated_summary.spend_today_usd["total"] == validated_board_agg.spend_today_usd["total"]

    # 4. OpenAPI schema validation
    openapi = client.app.openapi()
    board_schema_ref = openapi["paths"]["/api/staff/board"]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    summary_schema_ref = openapi["paths"]["/api/staff/summary"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert "StaffBoardResponse" in str(board_schema_ref)
    assert "StaffSummaryResponse" in str(summary_schema_ref)


@pytest.mark.unit
async def test_fetch_peer_board_serves_cached_board_on_transient_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    fleet_mod._LAST_GOOD_PEER_BOARD.clear()
    calls = 0

    async def fake_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _board("node-a-Runner", running=1)
        raise TimeoutError("peer sqlite read stalled during CI")

    monkeypatch.setattr(fleet_mod, "get_json", fake_get)
    name1, board1 = await fleet_mod.fetch_peer_board("node-a-Runner", "http://ct-grace:8321")
    assert name1 == "node-a-Runner"
    assert board1["status"] == "online"
    assert not board1.get("stale")

    name2, board2 = await fleet_mod.fetch_peer_board("node-a-Runner", "http://ct-grace:8321")
    assert name2 == "node-a-Runner"
    assert board2["status"] == "online"
    assert board2["stale"] is True
    assert len(board2["running"]) == 1
    fleet_mod._LAST_GOOD_PEER_BOARD.clear()
