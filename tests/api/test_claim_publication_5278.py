"""A claim must still belong to the caller when its mirror write returns."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from coordination import claim_state, claims
from coordination_fake_rm import FakeRM, bot, claim_status, install, lease_result
from fastapi.testclient import TestClient
from test_coordination_fail_closed_when_token_unset import open_tailnet_client

_HEADERS = {"Authorization": "Bearer bot-token", "X-Requested-With": "XMLHttpRequest"}
_KEY = {"repo": "Tools", "issue": 12, "agent": "codex", "session": "codex-12"}
_LIVE = "/api/coordination/claims/live?repo=Tools&issue=12"


@pytest.fixture()
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRM]:
    yield from install(tmp_path, monkeypatch, {"bot-token": bot("agent-codex")}, "Tools")


@pytest.mark.parametrize("change", ["released", "reclaimed", "expired", "unreadable", "renewed", "lost"])
def test_claim_rechecks_pr_epoch_after_mirror(
    tmp_path: Path, rm: FakeRM, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result())
    client: TestClient = open_tailnet_client(monkeypatch, ("100.64.0.9", 51000))
    assert client.get(_LIVE).json()["held"] is False
    activity: list[str] = []
    monkeypatch.setattr(claims, "record_job_claim_activity", lambda **kw: activity.append(kw["kind"]))
    original = claims.post_lease

    def mirror(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original(*args, **kwargs)
        rm.respond("check_agent_claim", claim_status(True, "codex"))
        with closing(claim_state.ClaimStateStore(tmp_path / "claim_state.sqlite3")) as peer:
            # A new epoch can have the very same agent and session.
            if change in {"released", "reclaimed"}:
                assert peer.release("Tools", 12, agent="codex", session="codex-12", kind="pr", token=1)
            if change in {"reclaimed", "renewed"}:
                epoch = peer.try_acquire("Tools", 12, agent="codex", session="codex-12", kind="pr")
                assert epoch.token == (2 if change == "reclaimed" else 1)
            if change in {"expired", "unreadable"}:
                deadline = 0 if change == "expired" else "broken"
                peer._execute("UPDATE issue_claims SET expires_at = ? WHERE kind = 'pr'", (deadline,))
            if change == "lost":
                peer._execute("DELETE FROM issue_claims WHERE kind = 'pr'")
        return result

    monkeypatch.setattr(claims, "post_lease", mirror)
    result = client.post("/api/coordination/claims", json={**_KEY, "kind": "pr"}, headers=_HEADERS)
    if change == "renewed":
        assert result.status_code == 200, result.text
        assert result.json()["lease_token"] == 1
        assert activity == ["claim"]
    else:
        assert result.status_code == 409, result.text
        detail = result.json()["detail"]
        if change == "lost":
            assert detail["error"] == "claim history conflict"
        else:
            assert detail["reason"] == "stale lease token"
        assert "claim" not in activity
    if change == "reclaimed":
        store = claim_state.get_store()
        row = store.read("Tools", 12, kind="pr")
        assert row is not None and row.token == 2
        assert [e["event"] for e in store.claim_log("Tools", 12, kind="pr")] == ["minted", "released", "reclaimed"]
    assert client.get(_LIVE).json()["held"] is True
    writes = [name for name, _ in rm.calls() if name in {"post_agent_lease", "release_agent_lease"}]
    assert writes == ["post_agent_lease"]
