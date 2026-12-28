"""HTTP bound: unrepresentable issue numbers are 422 before any RM call (#5485).

SQLite keys are signed 64-bit, so an issue above ``2**63 - 1`` cannot reach a
store or a remote at all: the operator claim/job/presence bodies and the three
claim query routes (``/claims``, ``/claims/live``, ``/claims/mirror``) must
answer 422 first. The largest positive SQLite integer stays valid, so a lane
cannot be locked out of legitimate high-numbered keys. The bound covers keys
only: a ``lease_token`` past it is still just a stale token (409, #5301).
"""

from __future__ import annotations

import pytest
from coordination import claim_state
from coordination import claims as claims_mod
from coordination_fake_rm import FakeRM, bot, claim_status, install, lease_result, release_result
from fastapi.testclient import TestClient

MAX_SQLITE_INTEGER = 2**63 - 1
OVERSIZED = MAX_SQLITE_INTEGER + 1
_HEADERS = {"Authorization": "Bearer bot-token", "X-Requested-With": "XMLHttpRequest"}
_SESSION = {"repo": "Tools", "session": "codex-5485"}
_BASE = {**_SESSION, "agent": "codex"}


@pytest.fixture()
def rm(tmp_path, monkeypatch) -> FakeRM:
    yield from install(tmp_path, monkeypatch, {"bot-token": bot("agent-codex")}, "Tools")


@pytest.fixture()
def client(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from coordination import claims_mirror as mirror  # noqa: PLC0415
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    monkeypatch.setattr(claims_mod, "evidence_fetch", lambda _path: [])
    monkeypatch.setattr(claims_mod, "classify_release_reason", lambda *_a, **_k: "completed")
    monkeypatch.setenv("CLAIMS_MIRROR_DB", str(rm.root.parent / "mirror.sqlite3"))
    mirror.reset_mirror_store()
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result())
    rm.respond("release_agent_lease", release_result())
    return open_tailnet_client(monkeypatch, ("100.64.0.9", 51000))


def _rm_scripts(rm: FakeRM) -> list[str]:
    return [name for name, _argv in rm.calls()]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/coordination/claims", {**_BASE, "issue": OVERSIZED, "intent": "implement"}),
        ("/api/coordination/claims/release", {**_BASE, "issue": OVERSIZED, "reason": "done", "lease_token": 1}),
        ("/api/coordination/jobs/claim", {**_BASE, "issue": OVERSIZED, "intent": "implement"}),
        # The heartbeat body has no ``agent`` field; sending one is a 422 whatever the issue is.
        ("/api/coordination/jobs/heartbeat", {**_SESSION, "issue": OVERSIZED, "fence": 1}),
        ("/api/coordination/jobs/release", {**_BASE, "issue": OVERSIZED, "fence": 1}),
        ("/api/coordination/presence", {**_BASE, "issue": OVERSIZED, "branch": "feat/5485"}),
    ],
)
def test_write_paths_reject_oversized_issue_before_rm(rm: FakeRM, client: TestClient, path: str, body: dict) -> None:
    resp = client.post(path, json=body, headers=_HEADERS)
    assert resp.status_code == 422, resp.text
    # The issue bound is the only reason for the 422, so dropping it fails here.
    assert resp.json()["detail"] == f"body.issue: Input should be less than or equal to {MAX_SQLITE_INTEGER}"
    assert _rm_scripts(rm) == [], f"RM was called for an unrepresentable issue: {rm.calls()}"


@pytest.mark.parametrize(
    "path",
    [
        "/api/coordination/claims",
        "/api/coordination/claims/live",
        "/api/coordination/claims/mirror",
    ],
)
def test_claim_query_routes_reject_oversized_issue_before_rm(rm: FakeRM, client: TestClient, path: str) -> None:
    resp = client.get(f"{path}?repo=Tools&issue={OVERSIZED}")
    assert resp.status_code == 422, resp.text
    assert _rm_scripts(rm) == [], f"RM was called for an unrepresentable issue: {rm.calls()}"


def test_largest_sqlite_issue_still_reads_and_claims(rm: FakeRM, client: TestClient) -> None:
    mirror_resp = client.get(f"/api/coordination/claims/mirror?repo=Tools&issue={MAX_SQLITE_INTEGER}")
    assert mirror_resp.status_code == 200, mirror_resp.text
    assert mirror_resp.json()["found"] is False

    claimed = client.post(
        "/api/coordination/claims",
        json={**_BASE, "issue": MAX_SQLITE_INTEGER, "intent": "implement"},
        headers=_HEADERS,
    )
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["lease_token"] >= 1


def test_normal_issue_and_pr_claim_keys_stay_separate(rm: FakeRM, client: TestClient) -> None:
    issue_claim = client.post(
        "/api/coordination/claims", json={**_BASE, "issue": 12, "intent": "implement"}, headers=_HEADERS
    )
    assert issue_claim.status_code == 200, issue_claim.text
    pr_claim = client.post(
        "/api/coordination/claims",
        json={**_BASE, "issue": 12, "kind": "pr", "session": "codex-pr", "intent": "review"},
        headers=_HEADERS,
    )
    # The pr kind must not be swept into the issue bound: 422 here would mean
    # the new range check rejected a legitimate PR key.
    assert pr_claim.status_code != 422, pr_claim.text


@pytest.mark.parametrize("token", [OVERSIZED, 2**128])
def test_oversized_lease_token_is_a_stale_409_and_keeps_the_claim(rm: FakeRM, client: TestClient, token: int) -> None:
    """A token is compared, never bound, so the key bound must not turn a stale one into a 500 (#5301)."""
    key = {**_BASE, "issue": 12}
    claimed = client.post("/api/coordination/claims", json={**key, "intent": "implement"}, headers=_HEADERS)
    assert claimed.status_code == 200, claimed.text
    held = claim_state.get_store().read("Tools", 12)
    assert held is not None

    stale = client.post("/api/coordination/claims/release", json={**key, "lease_token": token}, headers=_HEADERS)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["reason"] == "stale lease token"
    assert "release_agent_lease" not in _rm_scripts(rm)
    assert claim_state.get_store().read("Tools", 12) == held

    current = {**key, "lease_token": claimed.json()["lease_token"]}
    released = client.post("/api/coordination/claims/release", json=current, headers=_HEADERS)
    assert released.status_code == 200, released.text
