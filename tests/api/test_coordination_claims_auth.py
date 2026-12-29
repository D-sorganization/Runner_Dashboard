"""Fleet Coordination API: claims, briefing and the write-auth perimeter (issue #1229, epic #1192)."""

from __future__ import annotations

import sys
import types
from collections.abc import Iterator
from pathlib import Path

import identity
import pytest
from coordination_fake_rm import FakeRM, board, bot, claim_status, install, lease_result, release_result, session
from fastapi.testclient import TestClient
from staff.workspace import FLEET_RULES

from staff import scheduler as scheduler_mod

_XHR = {"X-Requested-With": "XMLHttpRequest"}
_BOT = {"Authorization": "Bearer bot-token", **_XHR}
_VIEWER = {"Authorization": "Bearer viewer-token", **_XHR}
_REMOTE = ("100.64.0.9", 51000)
_CLAIM = {"repo": "Tools", "issue": 12, "agent": "codex", "session": "codex-12", "intent": "implement"}


@pytest.fixture
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRM]:
    principals = {
        "bot-token": bot("agent-codex"),
        "cursor-token": bot("agent-cursor"),
        "viewer-token": identity.Principal(id="watcher", type="human", name="Watcher", roles=["viewer"]),
    }
    yield from install(tmp_path, monkeypatch, principals, repos="Tools")


def _client(monkeypatch: pytest.MonkeyPatch, peer: tuple[str, int] = _REMOTE) -> TestClient:
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    return open_tailnet_client(monkeypatch, peer)


@pytest.fixture
def client(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    del rm
    return _client(monkeypatch)


def _scripts(rm: FakeRM) -> list[str]:
    return [name for name, _ in rm.calls()]


# ── claims ───────────────────────────────────────────────────────────────
@pytest.mark.unit
def test_claim_check_returns_rm_json(rm: FakeRM, client: TestClient) -> None:
    held = claim_status(True, "gemini", "active lease", "2026-09-22T12:00:00+00:00")
    rm.respond("check_agent_claim", held)
    body = client.get("/api/coordination/claims/live?repo=Tools&issue=12").json()
    assert body["available"] is True and body["held"] is True and body["agent"] == "gemini"
    assert rm.calls()[0][1] == ["--repo", "Tools", "--issue", "12"]


@pytest.mark.unit
def test_claim_held_by_another_agent_is_409_and_posts_nothing(rm: FakeRM, client: TestClient) -> None:
    rm.respond("check_agent_claim", claim_status(True, "gemini", "active lease"))
    resp = client.post("/api/coordination/claims", json=_CLAIM, headers=_BOT)
    assert resp.status_code == 409
    assert resp.json()["detail"]["held_by"] == "gemini"
    assert _scripts(rm) == ["check_agent_claim"]


@pytest.mark.unit
def test_free_claim_posts_lease(rm: FakeRM, client: TestClient) -> None:
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result())
    resp = client.post("/api/coordination/claims", json=_CLAIM, headers=_BOT)
    assert resp.status_code == 200, resp.text
    assert resp.json()["lease"]["ok"] is True
    post = [argv for name, argv in rm.calls() if name == "post_agent_lease"][0]
    assert post == [
        *("--repo", "Tools", "--issue", "12"),
        *("--agent", "codex", "--session", "codex-12", "--intent", "implement"),
    ]


@pytest.mark.unit
def test_cursor_principal_posts_roster_id(rm: FakeRM, client: TestClient) -> None:
    """agent-cursor is not a roster id; RM accepts cursor-agent (#4270)."""
    from coordination.roster import reset_cache  # noqa: PLC0415

    rm.set_roster(("codex", "cursor-agent", "gemini"))
    reset_cache()
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result())
    headers = {"Authorization": "Bearer cursor-token", **_XHR}
    claim = {"repo": "Tools", "issue": 12, "session": "cursor-cli-1", "intent": "implement"}
    resp = client.post("/api/coordination/claims", json=claim, headers=headers)
    assert resp.status_code == 200, resp.text
    post = [argv for name, argv in rm.calls() if name == "post_agent_lease"][0]
    assert post[post.index("--agent") + 1] == "cursor-agent"

    rm.respond("agent_communicate:register", {"ok": True, "receipt": "c-1", "event": {"id": "e1"}})
    presence = {"session": "cursor-cli-1", "repo": "Tools", "issue": 12, "branch": "fix/cursor-roster"}
    resp = client.post("/api/coordination/presence", json=presence, headers=headers)
    assert resp.status_code == 200, resp.text
    registered = [argv for name, argv in rm.calls() if name == "agent_communicate" and "register" in argv]
    assert registered[0][registered[0].index("--agent") + 1] == "cursor-agent"


@pytest.mark.unit
def test_unknown_agent_lease_without_json_is_502(rm: FakeRM, client: TestClient) -> None:
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", None, stderr="ERROR: unknown agent")
    resp = client.post("/api/coordination/claims", json=_CLAIM, headers=_BOT)
    assert resp.status_code == 502
    assert "unknown agent" in resp.json()["detail"]["error"]


@pytest.mark.unit
def test_claim_release(rm: FakeRM, client: TestClient) -> None:
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result())
    claimed = client.post("/api/coordination/claims", json=_CLAIM, headers=_BOT)
    assert claimed.status_code == 200, claimed.text
    rm.respond("release_agent_lease", release_result())
    body = {**_CLAIM, "reason": "handed off", "lease_token": claimed.json()["lease_token"]}
    body.pop("intent")
    resp = client.post("/api/coordination/claims/release", json=body, headers=_BOT)
    assert resp.status_code == 200, resp.text
    argv = [argv for name, argv in rm.calls() if name == "release_agent_lease"][0]
    # No PR/branch evidence in the fake GitHub (#3274): the agent's own "handed off" is kept
    # as a note, not trusted as the outcome.
    assert argv[argv.index("--reason") + 1] == "abandoned: no PR or branch found for #12; agent reported: handed off"


# ── auth perimeter ───────────────────────────────────────────────────────
@pytest.mark.unit
def test_scope_presets_grant_coordination_write_to_bot_and_operator() -> None:
    assert "coordination.write" in identity.SCOPE_PRESETS["bot"]
    assert "coordination.write" in identity.SCOPE_PRESETS["operator"]
    assert "coordination.write" not in identity.SCOPE_PRESETS["viewer"]


@pytest.mark.unit
def test_anonymous_remote_write_is_401(rm: FakeRM, client: TestClient) -> None:
    assert client.post("/api/coordination/claims", json=_CLAIM, headers=_XHR).status_code == 401
    assert rm.calls() == []


@pytest.mark.unit
def test_principal_without_scope_is_403(rm: FakeRM, client: TestClient) -> None:
    assert client.post("/api/coordination/claims", json=_CLAIM, headers=_VIEWER).status_code == 403
    assert rm.calls() == []


@pytest.mark.unit
def test_write_without_csrf_header_is_403_even_with_bearer(rm: FakeRM, client: TestClient) -> None:
    headers = {"Authorization": "Bearer bot-token"}
    assert client.post("/api/coordination/claims", json=_CLAIM, headers=headers).status_code == 403
    assert rm.calls() == []


@pytest.mark.unit
def test_loopback_orchestrator_peer_may_write(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    rm.respond("agent_communicate:release", {"ok": True})
    resp = _client(monkeypatch, ("127.0.0.1", 50000)).post(
        "/api/coordination/presence/release", json={"session": "s-1", "repo": "Tools"}, headers=_XHR
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.unit
def test_fleet_token_is_not_a_write_credential(rm: FakeRM, client: TestClient, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("HUB_FLEET_TOKEN", "fleet-secret")
    headers = {"Authorization": "Bearer fleet-secret", **_XHR}
    assert client.post("/api/coordination/claims", json=_CLAIM, headers=headers).status_code == 401


@pytest.mark.unit
def test_reads_need_fleet_token_once_configured(rm: FakeRM, client: TestClient, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("HUB_FLEET_TOKEN", "fleet-secret")
    rm.respond("agent_communicate:list", board())
    assert client.get("/api/coordination/sessions").status_code == 401
    ok = client.get("/api/coordination/sessions", headers={"Authorization": "Bearer fleet-secret"})
    assert ok.status_code == 200 and ok.json()["available"] is True


# ── briefing ─────────────────────────────────────────────────────────────
@pytest.mark.unit
def test_briefing_without_priorities_module(rm: FakeRM, client: TestClient, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setitem(sys.modules, "priorities.service", None)
    rm.respond("agent_communicate:list", board(session("s1", "Tools"), session("s2", "Games")))
    scheduler_mod.get_scheduler().holds.replace(
        [{"text": "no bulk stale-queue cancel"}, {"text": "lifted", "active": False}]
    )
    body = client.get("/api/coordination/briefing?repo=Tools&agent=codex").json()
    assert body["repo"] == "Tools" and body["agent"] == "codex"
    assert body["priorities"] == []
    assert [h["text"] for h in body["holds"]] == ["no bulk stale-queue cancel"]
    assert [s["session"] for s in body["sessions"]] == ["s1"]
    assert body["staff_runs"] == []
    assert body["rules"] == [FLEET_RULES]
    assert "claims" in body["endpoints"] and "/api/coordination/claims" in body["claims_hint"]
    assert "generated_at" in body


@pytest.mark.unit
def test_briefing_uses_priorities_service_when_present(rm: FakeRM, client: TestClient, monkeypatch) -> None:  # noqa: ANN001
    fake = types.ModuleType("priorities.service")
    seen: list[int] = []

    def top_priorities(limit: int) -> list[dict]:
        seen.append(limit)
        return [{"rank": 1, "item": "ship coordination API"}]

    fake.top_priorities = top_priorities  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "priorities", types.ModuleType("priorities"))
    monkeypatch.setitem(sys.modules, "priorities.service", fake)
    rm.respond("agent_communicate:list", board())
    body = client.get("/api/coordination/briefing?repo=Tools").json()
    assert body["priorities"] == [{"rank": 1, "item": "ship coordination API"}]
    assert seen == [5]


@pytest.mark.unit
def test_briefing_survives_a_broken_priorities_service(rm: FakeRM, client: TestClient, monkeypatch) -> None:  # noqa: ANN001
    fake = types.ModuleType("priorities.service")

    def top_priorities(limit: int) -> list[dict]:
        raise RuntimeError("consensus.md unreadable")

    fake.top_priorities = top_priorities  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "priorities", types.ModuleType("priorities"))
    monkeypatch.setitem(sys.modules, "priorities.service", fake)
    rm.respond("agent_communicate:list", board())
    resp = client.get("/api/coordination/briefing?repo=Tools")
    assert resp.status_code == 200
    assert resp.json()["priorities"] == []
    assert any("priorities" in w for w in resp.json()["warnings"])


@pytest.mark.unit
def test_write_without_agent_needs_a_bot_principal(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "1")
    body = {"repo": "Tools", "issue": 12, "session": "s-12"}
    resp = _client(monkeypatch, ("127.0.0.1", 50000)).post("/api/coordination/claims", json=body, headers=_XHR)
    assert resp.status_code == 422
    assert "agent is required" in resp.json()["detail"]
    assert rm.calls() == []


@pytest.mark.unit
def test_briefing_without_repo_covers_every_repo(rm: FakeRM, client: TestClient) -> None:
    rm.respond("agent_communicate:list", board(session("s1", "Tools"), session("s2", "Games")))
    body = client.get("/api/coordination/briefing").json()
    assert body["repo"] is None
    assert {s["session"] for s in body["sessions"]} == {"s1", "s2"}
