"""Job-board release honours the CAS lease token minted at claim (#5301).

``jobs/claim`` returns the atomic ``lease_token`` alongside the job fence;
the matching ``jobs/release`` must accept it so a stale epoch cannot retire
a newer lease on the refill path, and forged token types are a 422-class
contract error before any GitHub write — never coerced by equality.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from coordination import claims as claims_mod
from coordination import jobs as jobs_mod
from coordination_fake_rm import FakeRM, bot, claim_status, install, lease_result, release_result
from coordination_fake_rm import issue as _issue
from fastapi.testclient import TestClient

_REMOTE = ("100.64.0.9", 51000)
_XHR = {"X-Requested-With": "XMLHttpRequest"}
_BOT = {"Authorization": "Bearer bot-token", **_XHR}
_ISSUE = 5301
_CLAIM = {"session": "codex-5301", "repo": "Tools", "issue": _ISSUE, "agent": "codex", "intent": "ship"}


def _evidence(number: int) -> Any:
    payload = _issue(number, labels=[])
    payload["state"] = "open"

    def fetch(path: str) -> Any:
        if path.endswith(f"/issues/{number}"):
            return payload
        return []

    return fetch


@pytest.fixture
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRM]:
    yield from install(tmp_path, monkeypatch, {"bot-token": bot("agent-codex")}, repos="Tools")


@pytest.fixture
def client(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    del rm
    return open_tailnet_client(monkeypatch, _REMOTE)


@pytest.fixture
def claimed(rm: FakeRM, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(claims_mod, "evidence_fetch", _evidence(_ISSUE))
    rm.respond("post_agent_lease", lease_result())
    posted = {"n": 0}
    real_post_lease = claims_mod.post_lease

    def post_lease(*a: Any, **k: Any) -> dict[str, Any]:
        posted["n"] += 1
        return real_post_lease(*a, **k)

    def check(repo: str, issue: int) -> dict[str, Any]:
        if posted["n"] == 0:
            return {"available": True, "held": False, "agent": "", "session": "", "reason": ""}
        return {
            "available": True,
            "held": True,
            "agent": "codex",
            "session": "codex-5301",
            "reason": "active lease",
            "expires_at": None,
        }

    with pytest.MonkeyPatch.context() as claim_mp:
        claim_mp.setattr(claims_mod, "post_lease", post_lease)
        claim_mp.setattr(claims_mod, "check", check)
        response = client.post("/api/coordination/jobs/claim", json=_CLAIM, headers=_BOT)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload["lease_token"], int) and payload["lease_token"] > 0
    rm.respond("check_agent_claim", {**claim_status(True, "codex", "active lease"), "session": "codex-5301"})
    rm.respond("release_agent_lease", release_result())
    return payload


def _release_body(payload: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    body = {
        "session": "codex-5301",
        "repo": "Tools",
        "issue": _ISSUE,
        "agent": "codex",
        "fence": payload["fence"],
        "lease_token": payload["lease_token"],
        "reason": "done",
    }
    body.update(overrides)
    return body


@pytest.mark.unit
def test_stale_lease_token_release_is_409_and_keeps_the_lease(
    rm: FakeRM, client: TestClient, claimed: dict[str, Any]
) -> None:
    stale = _release_body(claimed, lease_token=claimed["lease_token"] + 1)
    response = client.post("/api/coordination/jobs/release", json=stale, headers=_BOT)
    assert response.status_code == 409, response.text
    assert "release_agent_lease" not in [name for name, _argv in rm.calls()]

    current = client.post("/api/coordination/jobs/release", json=_release_body(claimed), headers=_BOT)
    assert current.status_code == 200, current.text


@pytest.mark.unit
@pytest.mark.parametrize("forged", [True, 1.0, "1", 0, -1])
def test_forged_lease_token_type_is_422_and_keeps_the_lease(
    rm: FakeRM, client: TestClient, claimed: dict[str, Any], forged: object
) -> None:
    response = client.post(
        "/api/coordination/jobs/release", json=_release_body(claimed, lease_token=forged), headers=_BOT
    )
    assert response.status_code == 422, response.text
    assert "release_agent_lease" not in [name for name, _argv in rm.calls()]


@pytest.mark.unit
@pytest.mark.parametrize("forged", [True, 1.0, "1", 0, float("nan"), float("inf")])
def test_release_job_unit_refuses_forged_token_before_any_github_call(
    rm: FakeRM, claimed: dict[str, Any], forged: object
) -> None:
    calls_before = len(rm.calls())
    with pytest.raises(ValueError, match="lease_token"):
        jobs_mod.release_job(
            "Tools",
            _ISSUE,
            agent="codex",
            session="codex-5301",
            fence=claimed["fence"],
            reason="done",
            lease_token=forged,  # type: ignore[arg-type]
        )
    assert len(rm.calls()) == calls_before
