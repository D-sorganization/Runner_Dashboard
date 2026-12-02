"""Tests for durable lane-prompt checkout, fencing, idempotency, and heartbeat."""

from __future__ import annotations

import concurrent.futures
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fcntl", reason="coordination_fake_rm transitively requires fcntl on POSIX")
from coordination_fake_rm import FakeRM, bot, install
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _make_store(tmp_path: Path):
    from coordination.lane_prompts import LanePromptStore

    store = LanePromptStore(db_path=tmp_path / "lane_prompts.sqlite3")
    store.register_assignment(
        lane_id="codex-desk-1",
        role="backlog-completion",
        repos=["Runner_Dashboard", "Repository_Management"],
        release_sha="949ede4d",
        package_hash="abc123",
        subagent_model="gpt-6-luna",
        max_children=2,
        task_focus="Clear stranded CLEAN PRs.",
    )
    return store


@pytest.fixture
def lane_rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRM]:
    import identity

    principals = {
        "codex-token": bot("agent-codex"),
        "claude-token": bot("agent-claude"),
        "op-token": identity.Principal(id="op-1", type="human", name="Operator", roles=["operator"]),
    }
    yield from install(tmp_path, monkeypatch, principals, repos="Runner_Dashboard")


@pytest.fixture
def lane_api(lane_rm: FakeRM, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Any]:
    from coordination import lane_prompts

    store = lane_prompts.LanePromptStore(db_path=tmp_path / "lane-api.sqlite3")
    monkeypatch.setattr(lane_prompts, "_default_store", store)
    store.register_assignment(
        lane_id="lane-a",
        role="worker",
        repos=["Runner_Dashboard"],
        release_sha="release-1",
        package_hash="hash-1",
        subagent_model="gpt-6-luna",
        max_children=1,
    )
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    return (
        open_tailnet_client(monkeypatch),
        store,
    )


_XHR = {"X-Requested-With": "XMLHttpRequest"}
_CODEX = {"Authorization": "Bearer codex-token", **_XHR}
_CLAUDE = {"Authorization": "Bearer claude-token", **_XHR}
_OPERATOR = {"Authorization": "Bearer op-token", **_XHR}


def test_concurrent_checkout_single_winner_and_idempotency_survives_restart(
    tmp_path: Path,
) -> None:
    """Concurrent checkouts yield 1 winner and 409 for loser; retries survive restart."""
    from coordination.lane_prompts import LaneConflictError, LanePromptStore

    store = _make_store(tmp_path)

    def _try_claim(idx: int):
        return store.checkout(
            session_id=f"sess-{idx}",
            principal="agent-codex",
            idempotency_key=f"idem-{idx}",
            lane_id="codex-desk-1",
            host="desk",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_try_claim, 1), pool.submit(_try_claim, 2)]
        winners = []
        conflicts = []
        for fut in futs:
            try:
                winners.append(fut.result())
            except LaneConflictError as exc:
                conflicts.append(exc)

    assert len(winners) == 1
    assert len(conflicts) == 1
    win = winners[0]
    assert win["fence_token"] == 1
    assert win["lane_id"] == "codex-desk-1"

    # Simulate process restart with a fresh store instance on the same SQLite DB.
    restarted = LanePromptStore(db_path=tmp_path / "lane_prompts.sqlite3")
    retry = restarted.checkout(
        session_id=win["session_id"],
        principal="agent-codex",
        idempotency_key=win["idempotency_key"],
        lane_id="codex-desk-1",
        host="desk",
    )
    assert retry["checkout_id"] == win["checkout_id"]
    assert retry["fence_token"] == win["fence_token"]

    # No-arg checkout resumes the active session's checkout.
    resumed = restarted.checkout(
        session_id=win["session_id"],
        principal="agent-codex",
        idempotency_key="idem-resume",
        host="desk",
    )
    assert resumed["checkout_id"] == win["checkout_id"]


def test_heartbeat_stale_fence_fails_and_expiry_allows_reclaim(tmp_path: Path) -> None:
    """Stale fence fails with 409; expired checkout can be reclaimed with higher fence."""
    from coordination.lane_prompts import StaleLaneFenceError

    store = _make_store(tmp_path)
    now = 1000.0
    c1 = store.checkout(
        session_id="sess-a",
        principal="agent-codex",
        idempotency_key="idem-a",
        lane_id="codex-desk-1",
        host="desk",
        ttl_sec=60,
        now=now,
    )
    assert c1["fence_token"] == 1

    # Heartbeat without progress keeps progress_at unchanged.
    hb = store.heartbeat(
        checkout_id=c1["checkout_id"],
        fence_token=1,
        session_id="sess-a",
        ttl_sec=60,
        progress=False,
        now=1030.0,
    )
    assert hb["heartbeat_at"] == 1030.0
    assert hb["progress_at"] is None

    # Wrong fence fails.
    with pytest.raises(StaleLaneFenceError):
        store.heartbeat(
            checkout_id=c1["checkout_id"],
            fence_token=99,
            session_id="sess-a",
            now=1035.0,
        )

    # After expiry (1030 + 60 = 1090), another session can reclaim with fence_token=2.
    c2 = store.checkout(
        session_id="sess-b",
        principal="agent-codex",
        idempotency_key="idem-b",
        role="backlog-completion",
        host="desk",
        ttl_sec=60,
        now=1100.0,
    )
    assert c2["fence_token"] == 2
    assert c2["session_id"] == "sess-b"

    # Old holder cannot release with stale fence.
    with pytest.raises(StaleLaneFenceError):
        store.release(
            checkout_id=c1["checkout_id"],
            fence_token=1,
            session_id="sess-a",
            now=1105.0,
        )

    rel = store.release(
        checkout_id=c2["checkout_id"],
        fence_token=2,
        session_id="sess-b",
        now=1110.0,
    )
    assert rel["status"] == "released"


def test_checkout_role_mismatch_returns_role_unavailable(
    lane_rm: FakeRM, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordination import lane_prompts

    store = lane_prompts.LanePromptStore(db_path=tmp_path / "role-4630.sqlite3")
    monkeypatch.setattr(lane_prompts, "_default_store", store)
    store.register_assignment(
        lane_id="codex-node-b-2",
        role="backlog-completion",
        repos=["Runner_Dashboard"],
        release_sha="release-1",
        package_hash="hash-1",
        subagent_model="gpt-6-luna",
        max_children=1,
    )
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    client = open_tailnet_client(monkeypatch)
    response = client.post(
        "/api/coordination/lane-prompts/checkout",
        json={
            "session_id": "codex-cli-node-b-20261122-170757",
            "idempotency_key": "idem-role-4630",
            "lane_id": "codex-node-b-2",
            "role": "acceptance-review",
            "host": "node-b",
        },
        headers=_CODEX,
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["role_unavailable"] is True
    assert detail["requested_role"] == "acceptance-review"
    assert detail["assigned_role"] == "backlog-completion"


def test_active_checkout_role_change_returns_role_unavailable(lane_api: tuple[TestClient, Any]) -> None:
    client, store = lane_api
    payload = {"session_id": "codex-resume", "idempotency_key": "original-key", "lane_id": "lane-a"}
    original = client.post("/api/coordination/lane-prompts/checkout", json=payload, headers=_CODEX)
    assert original.status_code == 200, original.text
    store.register_assignment(
        lane_id="lane-a",
        role="acceptance-review",
        repos=["Runner_Dashboard"],
        release_sha="release-2",
        package_hash="hash-2",
        subagent_model="gpt-6-luna",
        max_children=1,
    )
    response = client.post(
        "/api/coordination/lane-prompts/checkout",
        json={**payload, "idempotency_key": "resume-key", "role": "acceptance-review"},
        headers=_CODEX,
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["role_unavailable"] is True
    assert detail["requested_role"] == "acceptance-review"
    assert detail["assigned_role"] == "worker"
    assert detail["reason"]
    assert store.list_catalog()[0]["active_checkout_id"] == original.json()["checkout_id"]


def test_checkout_rejects_a_session_outside_the_bot_namespace(
    lane_api: tuple[TestClient, Any],
) -> None:
    client, _store = lane_api
    response = client.post(
        "/api/coordination/lane-prompts/checkout",
        json={
            "session_id": "claude-owner",
            "idempotency_key": "idem-1",
            "lane_id": "lane-a",
        },
        headers=_CODEX,
    )
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("path", ["heartbeat", "release"])
def test_lane_mutations_reject_another_agents_session(lane_api: tuple[TestClient, Any], path: str) -> None:
    client, store = lane_api
    checkout = store.checkout(
        session_id="codex-owner",
        principal="agent-codex",
        idempotency_key="owner-key",
        lane_id="lane-a",
    )
    body = {
        "checkout_id": checkout["checkout_id"],
        "fence_token": checkout["fence_token"],
        "session_id": "codex-owner",
    }
    if path == "release":
        body["reason"] = "completed"
    response = client.post(f"/api/coordination/lane-prompts/{path}", json=body, headers=_CLAUDE)
    assert response.status_code == 403, response.text
    assert store.list_catalog()[0]["active_checkout_id"] == checkout["checkout_id"]


def test_idempotency_key_is_scoped_to_principal_and_session(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    first = store.checkout(
        session_id="codex-owner",
        principal="agent-codex",
        idempotency_key="reused-key",
        lane_id="codex-desk-1",
        host="desk",
    )
    store.release(
        checkout_id=first["checkout_id"],
        fence_token=first["fence_token"],
        session_id="codex-owner",
    )
    second = store.checkout(
        session_id="codex-owner-2",
        principal="agent-claude",
        idempotency_key="reused-key",
        lane_id="codex-desk-1",
        host="desk",
    )
    assert second["checkout_id"] != first["checkout_id"]
    assert second["session_id"] == "codex-owner-2"
    assert second["principal"] == "agent-claude"


def test_force_release_route_rejects_bots_and_accepts_operator(lane_api: tuple[TestClient, Any]) -> None:
    """Bots cannot force-release; an operator can, without the holder's fence (#4677)."""
    client, store = lane_api
    checkout = store.checkout(
        session_id="codex-owner",
        principal="agent-codex",
        idempotency_key="owner-key",
        lane_id="lane-a",
    )
    denied = client.post(
        "/api/coordination/lane-prompts/force-release",
        json={"lane_id": "lane-a", "reason": "dead pid"},
        headers=_CLAUDE,
    )
    assert denied.status_code == 403, denied.text
    assert store.list_catalog()[0]["active_checkout_id"] == checkout["checkout_id"]

    missing = client.post(
        "/api/coordination/lane-prompts/force-release",
        json={"reason": "dead pid"},
        headers=_OPERATOR,
    )
    assert missing.status_code == 422, missing.text

    released = client.post(
        "/api/coordination/lane-prompts/force-release",
        json={"checkout_id": checkout["checkout_id"], "reason": "dead pid"},
        headers=_OPERATOR,
    )
    assert released.status_code == 200, released.text
    body = released.json()
    assert body["force_released"] is True
    assert body["released_by"] == "principal:op-1"
    assert body["status"] == "released"
    assert store.list_catalog()[0]["active_checkout_id"] is None
