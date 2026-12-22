"""Fleet Home host > repo > lane > PR rows (#5217, epic #5222)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import cache_utils
import fleet_status_cache as fsc
import pytest
from coordination import hub_sessions

_NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
_FRESH = "2026-12-22T11:59:30Z"
_OLD = "2026-12-22T11:00:00Z"
_REGISTRY = {"machines": [{"name": "Desk", "aliases": ["desk-host"]}]}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(cache_utils, "_main_cache", cache_utils.Cache("host-lanes-unit"))
    monkeypatch.setattr(cache_utils, "_swr_refreshes", {})
    hub_sessions.reset_hub_sessions()
    fsc.reset_last_samples()
    yield
    hub_sessions.reset_hub_sessions()
    fsc.reset_last_samples()


def _pr(number: int, *, repo: str = "org/Tools", head_ref: str = "", issues: tuple[int, ...] = ()) -> dict[str, Any]:
    return {
        "repository": repo,
        "number": number,
        "title": f"PR {number}",
        "url": f"https://github.com/{repo}/pull/{number}",
        "draft": False,
        "head_ref": head_ref,
        "linked_issues": list(issues),
    }


def _lane(session: str, machine: str | None, **extra: Any) -> dict[str, Any]:
    return {"session": session, "agent": "codex", "machine": machine, "repo": "Tools", "source": "hub", **extra}


def _status(**hosts: dict[str, Any]) -> dict[str, Any]:
    return fsc.with_host_telemetry_freshness(hosts, now=_NOW)


def _build(status: dict[str, Any], sessions: list[dict[str, Any]], prs: list[dict[str, Any]]) -> dict[str, Any]:
    from coordination.host_lanes import build_host_rows

    return build_host_rows(status, sessions, prs, registry=_REGISTRY)


def _shape(row: dict[str, Any]) -> dict[str, dict[str, list[int]]]:
    return {
        repo["repo"]: {lane["session"]: [pr["number"] for pr in lane["prs"]] for lane in repo["lanes"]}
        for repo in row["repos"]
    }


def test_online_host_lists_lanes_with_repo_and_linked_pr() -> None:
    sessions = [
        _lane("by-branch", "Desk", branch="feat/x"),
        _lane("by-issue", "desk-host", target="issue:9"),
        _lane("by-pr", "DESK", target="pr:13"),
        _lane("no-pr", "Desk", repo="Other"),
    ]
    prs = [_pr(11, head_ref="feat/x"), _pr(12, issues=(9,)), _pr(13)]

    rows = _build(_status(Desk={"timestamp": _FRESH}), sessions, prs)

    (host,) = rows["hosts"]
    assert (host["host"], host["online"], host["stale"]) == ("Desk", True, False)
    assert _shape(host) == {"Other": {"no-pr": []}, "Tools": {"by-branch": [11], "by-issue": [12], "by-pr": [13]}}
    assert host["repos"][1]["lanes"][0]["prs"][0]["url"] == "https://github.com/org/Tools/pull/11"
    assert rows["unattributed"]["repos"] == []


def test_same_numbers_in_another_repo_do_not_link() -> None:
    rows = _build(
        _status(Desk={"timestamp": _FRESH}),
        [_lane("a", "Desk", branch="feat/x", issue=9)],
        [_pr(11, repo="org/Other", head_ref="feat/x", issues=(9,))],
    )

    assert _shape(rows["hosts"][0]) == {"Tools": {"a": []}}


def test_work_without_a_known_host_is_unattributed() -> None:
    sessions = [_lane("cloud-lane", "cloud", branch="feat/x"), _lane("board-lane", None)]

    rows = _build(_status(Desk={"timestamp": _FRESH}), sessions, [_pr(11, head_ref="feat/x")])

    assert rows["hosts"][0]["repos"] == []
    assert _shape(rows["unattributed"]) == {"Tools": {"board-lane": [], "cloud-lane": [11]}}
    assert rows["unattributed"]["repos"][0]["lanes"][1]["machine"] == "cloud"


def test_open_prs_stay_visible_as_unattributed_after_a_hub_restart() -> None:
    status = _status(Desk={"timestamp": _FRESH})
    prs = [_pr(11, head_ref="feat/x")]
    hub_sessions.upsert(_lane("lane-a", "Desk", branch="feat/x"))
    before = _build(status, hub_sessions.list_sessions(), prs)
    assert _shape(before["hosts"][0]) == {"Tools": {"lane-a": [11]}}
    assert before["unattributed"]["repos"] == []

    hub_sessions.reset_hub_sessions()  # the registry is in memory: a restart empties it
    after = _build(status, hub_sessions.list_sessions(), prs)

    assert after["hosts"][0]["repos"] == []
    (repo,) = after["unattributed"]["repos"]
    assert (repo["repo"], repo["lanes"], [pr["number"] for pr in repo["prs"]]) == ("Tools", [], [11])


def test_board_row_takes_its_host_from_the_hub_registration() -> None:
    """``/sessions`` keeps the board row over the hub row, and board rows carry no machine."""
    hub_sessions.upsert(_lane("lane-a", "Desk", target="issue:9"))
    board_row = {"session": "lane-a", "agent": "codex", "repo": "Tools", "branch": "feat/x", "source": "board"}

    (joined,) = hub_sessions.with_hub_machines([board_row])

    assert joined["machine"] == "Desk"
    assert joined["branch"] == "feat/x"
    assert "machine" not in board_row


@pytest.mark.asyncio
async def test_offline_host_keeps_its_last_sample_time() -> None:
    key = fsc.fleet_status_cache_key(exclude_pools=False)

    async def collect_online() -> dict[str, Any]:
        return {"Desk": {"timestamp": _OLD}}

    async def collect_offline() -> dict[str, Any]:
        return {"Desk": {"status": "offline"}, "Never": {"status": "offline"}}

    await fsc.serve_fleet_status(key, collect_online, now=_NOW)
    cache_utils.cache_delete(key)
    status = await fsc.serve_fleet_status(key, collect_offline, now=_NOW)
    rows = {row["host"]: row for row in _build(status, [], [])["hosts"]}

    assert (rows["Desk"]["online"], rows["Desk"]["stale"]) == (False, True)
    assert rows["Desk"]["_sampled_at"] == _OLD
    assert rows["Desk"]["sample_label"] == f"Last sampled {_OLD}"
    assert rows["Never"]["_sampled_at"] is None
    assert rows["Never"]["sample_label"] == "No sample since hub start"


@pytest.mark.asyncio
async def test_failed_pr_read_still_returns_host_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordination import host_lanes

    async def status() -> dict[str, Any]:
        return _status(Desk={"timestamp": _FRESH})

    async def sessions(repo: str | None) -> dict[str, Any]:
        return {"available": True, "sessions": [_lane("a", "Desk")], "warnings": []}

    async def prs() -> dict[str, Any]:
        raise RuntimeError("gh down")

    monkeypatch.setattr(host_lanes, "_fleet_status", status)
    monkeypatch.setattr(host_lanes.service, "sessions", sessions)
    monkeypatch.setattr(host_lanes, "_open_prs", prs)
    monkeypatch.setattr(host_lanes, "load_machine_registry", lambda: _REGISTRY)

    body = await host_lanes.host_lanes()

    assert _shape(body["hosts"][0]) == {"Tools": {"a": []}}
    assert body["prs_available"] is False
    assert body["warnings"] == ["open PRs unavailable: gh down"]
    assert body["generated_at"]


def test_host_lanes_route_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient
    from identity import require_coordination_reader
    from server import app

    async def fake() -> dict[str, Any]:
        return {"hosts": [], "unattributed": {"repos": []}}

    monkeypatch.setattr("coordination.host_lanes.host_lanes", fake)
    monkeypatch.setitem(app.dependency_overrides, require_coordination_reader, lambda: "test-peer")

    resp = TestClient(app, raise_server_exceptions=False).get("/api/coordination/host-lanes")

    assert resp.status_code == 200, resp.text
    assert resp.json()["unattributed"] == {"repos": []}
