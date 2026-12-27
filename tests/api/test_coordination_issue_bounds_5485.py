"""HTTP bound: unrepresentable issue numbers are 422 before any RM call (#5485).

SQLite keys are signed 64-bit, so an issue above ``2**63 - 1`` cannot reach a
store or a remote at all: the operator claim/job/presence bodies and the three
claim query routes (``/claims``, ``/claims/live``, ``/claims/mirror``) must
answer 422 first. The largest positive SQLite integer stays valid, so a lane
cannot be locked out of legitimate high-numbered keys.
"""

from __future__ import annotations

import pytest
from coordination import claims as claims_mod
from coordination_fake_rm import FakeRM, bot, claim_status, install, lease_result
from fastapi.testclient import TestClient

MAX_SQLITE_INTEGER = 2**63 - 1
OVERSIZED = MAX_SQLITE_INTEGER + 1
_HEADERS = {"Authorization": "Bearer bot-token", "X-Requested-With": "XMLHttpRequest"}
_BASE = {"repo": "Tools", "session": "codex-5485", "agent": "codex"}


@pytest.fixture()
def rm(tmp_path, monkeypatch) -> FakeRM:
    yield from install(tmp_path, monkeypatch, {"bot-token": bot("agent-codex")}, "Tools")


@pytest.fixture()
def client(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from coordination import claims_mirror as mirror  # noqa: PLC0415
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    monkeypatch.setattr(claims_mod, "evidence_fetch", lambda _path: [])
    monkeypatch.setenv("CLAIMS_MIRROR_DB", str(rm.root.parent / "mirror.sqlite3"))
    mirror.reset_mirror_store()
    rm.respond("check_agent_claim", claim_status(False))
    rm.respond("post_agent_lease", lease_result())
    return open_tailnet_client(monkeypatch, ("100.64.0.9", 51000))


def _rm_scripts(rm: FakeRM) -> list[str]:
    return [name for name, _argv in rm.calls()]


@pytest.mark.parametrize(
    ("path", "extra"),
    [
        ("/api/coordination/claims", {"issue": OVERSIZED, "intent": "implement"}),
        ("/api/coordination/claims/release", {"issue": OVERSIZED, "reason": "done", "lease_token": 1}),
        ("/api/coordination/jobs/claim", {"issue": OVERSIZED, "intent": "implement"}),
        ("/api/coordination/jobs/heartbeat", {"issue": OVERSIZED, "fence": 1}),
        ("/api/coordination/jobs/release", {"issue": OVERSIZED, "fence": 1}),
        ("/api/coordination/presence", {"issue": OVERSIZED, "branch": "feat/5485"}),
    ],
)
def test_write_paths_reject_oversized_issue_before_rm(rm: FakeRM, client: TestClient, path: str, extra: dict) -> None:
    resp = client.post(path, json={**_BASE, **extra}, headers=_HEADERS)
    assert resp.status_code == 422, resp.text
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
