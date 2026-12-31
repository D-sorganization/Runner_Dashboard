"""HTTP contract (#5278): lane releases carry their lease token; only the hub closes an epoch without one.

``POST /api/coordination/claims/release`` used to accept token-less releases from anyone and let
agent+session alone decide. A bot (lane) release without the token its claim minted is now a 422
and touches nothing; the token-less close survives only for an unrestricted hub caller (the Fleet
Command operator path) and is recorded as a ``force_released`` claim decision. ``force`` is not a
request field — it comes from the caller's identity, so a lane cannot smuggle it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import identity
import pytest
from coordination import claim_state as claim_state_mod
from coordination import claims as claims_mod
from coordination import claims_check_cache
from coordination.rm_scripts import ScriptResult
from coordination_fake_rm import FakeRM, bot, claim_status, install, lease_result, release_result
from fastapi.testclient import TestClient

_HEADERS = {"Authorization": "Bearer bot-token", "X-Requested-With": "XMLHttpRequest"}
_OP_HEADERS = {"Authorization": "Bearer op-token", "X-Requested-With": "XMLHttpRequest"}
_KEY = {"repo": "Tools", "issue": 12, "agent": "codex", "session": "codex-12"}
_RELEASE = "/api/coordination/claims/release"


@pytest.fixture()
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRM]:
    principals = {
        "bot-token": bot("agent-codex"),
        "op-token": identity.Principal(id="user", type="human", name="Operator", roles=["operator"]),
    }
    yield from install(tmp_path, monkeypatch, principals, "Tools")


@pytest.fixture()
def client(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    monkeypatch.setattr(claims_mod, "evidence_fetch", lambda _path: [])
    monkeypatch.setattr(claims_mod, "classify_release_reason", lambda *_a, **_k: "completed")
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result())
    rm.respond("release_agent_lease", release_result())
    return open_tailnet_client(monkeypatch, ("100.64.0.9", 51000))


def _claim(client: TestClient) -> int:
    claimed = client.post("/api/coordination/claims", json=_KEY, headers=_HEADERS)
    assert claimed.status_code == 200, claimed.text
    return int(claimed.json()["lease_token"])


def _release_scripts(rm: FakeRM) -> list[str]:
    return [name for name, _argv in rm.calls()]


def test_lane_release_without_a_token_is_422_and_keeps_the_lease(rm: FakeRM, client: TestClient) -> None:
    token = _claim(client)
    refused = client.post(_RELEASE, json={**_KEY, "reason": "done"}, headers=_HEADERS)
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["reason"] == "lease token required"
    assert "release_agent_lease" not in _release_scripts(rm)
    released = client.post(_RELEASE, json={**_KEY, "reason": "done", "lease_token": token}, headers=_HEADERS)
    assert released.status_code == 200, released.text


def test_operator_release_without_a_token_is_a_force_event(rm: FakeRM, client: TestClient) -> None:
    token = _claim(client)
    forced = client.post(_RELEASE, json={**_KEY, "reason": "stale lane cleanup"}, headers=_OP_HEADERS)
    assert forced.status_code == 200, forced.text
    entries = claim_state_mod.get_store().claim_log("Tools", 12)
    accepted = [e for e in entries if e["event"] == "force_released" and e["outcome"] == "accepted"]
    assert [e["token"] for e in accepted] == [token]
    assert claim_state_mod.get_store().read("Tools", 12) is None


def test_force_is_not_client_selectable(rm: FakeRM, client: TestClient) -> None:
    token = _claim(client)
    smuggled = client.post(
        _RELEASE, json={**_KEY, "reason": "done", "lease_token": token, "force": True}, headers=_HEADERS
    )
    assert smuggled.status_code == 422, smuggled.text
    assert "release_agent_lease" not in _release_scripts(rm)


@pytest.mark.parametrize("operation", ["claim", "release", "force"])
@pytest.mark.parametrize("restore", [False, True], ids=["lost", "restored"])
def test_inconsistent_operator_row_blocks_mirror_writes(
    rm: FakeRM, client: TestClient, operation: str, restore: bool
) -> None:
    token = _claim(client)
    store = claim_state_mod.get_store()
    if restore:
        assert store.force_release("Tools", 12, actor="hub") == token
        store._execute("UPDATE issue_claims SET state = 'held'")
    else:
        store._execute("DELETE FROM issue_claims")
    before = store.claim_log("Tools", 12)
    if operation == "claim":
        result = client.post("/api/coordination/claims", json=_KEY, headers=_HEADERS)
    elif operation == "force":
        result = client.post(_RELEASE, json={**_KEY, "reason": "cleanup"}, headers=_OP_HEADERS)
    else:
        result = client.post(_RELEASE, json={**_KEY, "reason": "done", "lease_token": token}, headers=_HEADERS)
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["error"] == "claim history conflict"
    if not restore:
        assert result.json()["detail"]["reason"] == "missing durable claim row"
    assert _release_scripts(rm).count("post_agent_lease") == 1
    assert "release_agent_lease" not in _release_scripts(rm)
    assert store.claim_log("Tools", 12) == before


@pytest.mark.parametrize(
    ("replacement", "lost_row"),
    [(None, False), ("codex-12", False), ("another-session", False), pytest.param(None, True, id="lost-row")],
)
def test_refused_close_after_mirror_is_a_conflict(
    client: TestClient,
    rm: FakeRM,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str | None,
    lost_row: bool,
) -> None:
    """Another hub closes or replaces the epoch while this hub waits for RM."""
    token = _claim(client)
    rm.respond("check_agent_claim", claim_status(True, "codex"))
    assert claims_check_cache.read("Tools", 12)["held"] is True
    activity = Mock()
    monkeypatch.setattr(claims_mod, "record_job_claim_activity", activity)
    run = claims_mod.run_module

    def interleave(module: str, *args: str) -> ScriptResult:
        result = run(module, *args)
        if module == "release_agent_lease":
            with closing(claim_state_mod.ClaimStateStore(tmp_path / "claim_state.sqlite3")) as peer:
                assert peer.release("Tools", 12, agent="codex", session="codex-12", token=token)
                if lost_row:
                    peer._execute("DELETE FROM issue_claims")
                if replacement:
                    successor = peer.try_acquire("Tools", 12, agent="codex", session=replacement)
                    assert successor.acquired and successor.token == token + 1
            rm.respond("check_agent_claim", claim_status(bool(replacement), reason="after mirror"))
        return result

    monkeypatch.setattr(claims_mod, "run_module", interleave)
    response = client.post(_RELEASE, json={**_KEY, "reason": "done", "lease_token": token}, headers=_HEADERS)
    assert response.status_code == 409, response.text
    assert _release_scripts(rm).count("release_agent_lease") == 1
    activity.assert_not_called()
    store = claim_state_mod.get_store()
    assert claims_check_cache.read("Tools", 12)["reason"] == "after mirror"
    if lost_row:
        assert response.json()["detail"]["error"] == "claim history conflict"
        assert [e["event"] for e in store.claim_log("Tools", 12)] == ["minted", "released"]
        return
    assert response.json()["detail"]["reason"] == "stale lease token"
    assert store.claim_log("Tools", 12)[-1]["outcome"] == "rejected"
    assert store.verify_claim_lineage("Tools", 12).consistent
    row = store.read("Tools", 12)
    if replacement:
        assert row and (row.session, row.token) == (replacement, token + 1)
    else:
        assert row is None
