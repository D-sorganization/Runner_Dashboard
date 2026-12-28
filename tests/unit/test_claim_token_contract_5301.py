"""Tokened issue-lease contract on the refill (job-board) path and at the CAS store (#5301).

The hub claim surface already mints a fencing token; the production refill
path (``jobs.claim_job``) must hand that token to its caller, its rollback
paths must not retire a newer epoch, and a forged token of the wrong type
(bool/float/str) or a non-integer issue number must be a contract error
before any GitHub write — never an accidental ``== 1`` match.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from coordination import claim_state as claim_state_mod
from coordination import claims as claims_mod
from coordination import jobs as jobs_mod

from tests.api.coordination_fake_rm import (
    FakeRM,
    claim_status,
    install,
    lease_result,
    patch_gh_list_fetch,
    release_result,
)
from tests.api.coordination_fake_rm import (
    issue as fake_issue,
)

REPO = "Tools"
ISSUE = 5301
AGENT = "codex"
SESSION = f"{AGENT}-lane"


@pytest.fixture
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRM]:
    generator = install(tmp_path, monkeypatch, {}, repos=REPO)
    fake = next(generator)
    claim_state_mod.reset_claim_state_store()
    monkeypatch.setattr(claims_mod, "evidence_fetch", lambda _path: [])
    monkeypatch.setattr(claims_mod, "classify_release_reason", lambda *_a, **_k: "completed")
    monkeypatch.setattr(claims_mod, "record_job_claim_activity", lambda **_k: None)
    fake.respond("check_agent_claim", claim_status(False))
    fake.respond("post_agent_lease", lease_result())
    fake.respond("release_agent_lease", release_result())
    try:
        yield fake
    finally:
        claim_state_mod.reset_claim_state_store()
        next(generator, None)


def _claim() -> int:
    return int(claims_mod.claim(REPO, ISSUE, agent=AGENT, session=SESSION, intent="test")["lease_token"])


def _release_calls(rm: FakeRM) -> int:
    return sum(name == "release_agent_lease" for name, _argv in rm.calls())


@pytest.mark.unit
@pytest.mark.parametrize("forged", [True, 1.0, "1", 0, -1, float("nan"), float("inf"), float("-inf")])
def test_forged_token_types_are_refused_before_any_write(rm: FakeRM, forged: object) -> None:
    """bool/float/str tokens equal to the epoch in Python must not retire the lease."""
    token = _claim()
    assert token == 1
    with pytest.raises(ValueError, match="lease_token"):
        claims_mod.release(REPO, ISSUE, agent=AGENT, session=SESSION, reason="done", lease_token=forged)  # type: ignore[arg-type]
    assert _release_calls(rm) == 0
    row = claim_state_mod.get_store().read(REPO, ISSUE)
    assert row is not None and row.token == token


@pytest.mark.unit
@pytest.mark.parametrize("bad_issue", [True, 5301.0, 5301.9, "5301", 0, -3, float("nan"), float("inf")])
def test_non_integer_issue_numbers_are_refused_by_the_store(tmp_path: Path, bad_issue: object) -> None:
    """The CAS key must not silently coerce bool/float/str issue numbers."""
    store = claim_state_mod.ClaimStateStore(tmp_path / "claims.sqlite3")
    try:
        with pytest.raises(ValueError, match="issue"):
            store.try_acquire(REPO, bad_issue, agent=AGENT, session=SESSION)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="issue"):
            store.read(REPO, bad_issue)  # type: ignore[arg-type]
    finally:
        store.close()


@pytest.mark.unit
def test_unstorable_positive_token_is_stale_on_comparison(rm: FakeRM) -> None:
    """An oversized release token cannot match any epoch and never reaches the mirror."""
    token = _claim()
    with pytest.raises(claims_mod.StaleLeaseTokenError):
        claims_mod.release(REPO, ISSUE, agent=AGENT, session=SESSION, reason="done", lease_token=2**63)
    assert _release_calls(rm) == 0
    assert claims_mod.require_lease_token(REPO, ISSUE, agent=AGENT, session=SESSION, token=token).token == token


@pytest.mark.unit
def test_lease_token_must_fit_sqlite_integer() -> None:
    """The largest storable epoch is valid. An unbindable epoch is a contract error."""
    maximum = 2**63 - 1
    assert claim_state_mod.validate_lease_token(maximum) == maximum
    with pytest.raises(ValueError, match="lease_token"):
        claim_state_mod.validate_lease_token(maximum + 1)


@pytest.mark.unit
@pytest.mark.parametrize("forged", [True, 1.0, "1"])
def test_store_release_refuses_forged_token_types(tmp_path: Path, forged: object) -> None:
    store = claim_state_mod.ClaimStateStore(tmp_path / "claims.sqlite3")
    try:
        assert store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).token == 1
        with pytest.raises(ValueError, match="lease_token"):
            store.release(REPO, ISSUE, agent=AGENT, session=SESSION, token=forged)  # type: ignore[arg-type]
        row = store.read(REPO, ISSUE)
        assert row is not None and row.token == 1
    finally:
        store.close()


@pytest.mark.unit
def test_claim_job_returns_the_cas_lease_token(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> None:
    """The refill path hands its caller the atomic token, not only the job fence."""
    payload = fake_issue(ISSUE)
    payload["state"] = "open"

    def fetch(path: str) -> Any:
        if path.endswith(f"/issues/{ISSUE}"):
            return payload
        return []

    patch_gh_list_fetch(monkeypatch, fetch)
    posts = {"n": 0}
    real_post_lease = claims_mod.post_lease

    def post_lease(*args: Any, **kwargs: Any) -> dict[str, Any]:
        posts["n"] += 1
        return real_post_lease(*args, **kwargs)

    def check(_repo: str, _issue: int) -> dict[str, Any]:
        if posts["n"] == 0:
            return {"available": True, "held": False, "agent": "", "session": "", "reason": ""}
        return {
            "available": True,
            "held": True,
            "agent": AGENT,
            "session": SESSION,
            "reason": "lease",
            "expires_at": None,
        }

    monkeypatch.setattr(claims_mod, "post_lease", post_lease)
    monkeypatch.setattr(claims_mod, "check", check)
    result = jobs_mod.claim_job(REPO, ISSUE, agent=AGENT, session=SESSION, intent="ship")
    row = claim_state_mod.get_store().read(REPO, ISSUE)
    assert row is not None
    assert result["lease_token"] == row.token
    assert isinstance(result["lease_token"], int) and not isinstance(result["lease_token"], bool)
    assert math.isfinite(float(result["lease_token"]))


@pytest.mark.unit
def test_abandon_acquire_with_stale_token_keeps_the_newer_epoch(rm: FakeRM, tmp_path: Path) -> None:
    """Rollback of an older epoch must not retire a lease that replaced it."""
    store = claim_state_mod.get_store()
    first = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    store._execute("UPDATE issue_claims SET expires_at = 1")
    second = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    assert second.token == first.token + 1
    store.abandon_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, token=first.token)
    row = store.read(REPO, ISSUE)
    assert row is not None and row.token == second.token
    store.abandon_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, token=second.token)
    assert store.read(REPO, ISSUE) is None
