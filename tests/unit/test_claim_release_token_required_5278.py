"""#5278 remainder: a release names the lease token it closes; the hub closes epochs with a force event.

The operator path (``claims.release`` / ``POST /api/coordination/claims/release``) used to fall
back to "agent+session alone decides" when no token was sent, so a stale lane could release an
epoch it never held. There is now no fallback: every release presents its token, and the only
token-less close is a hub-side force release, which appends one auditable ``force_released``
decision entry naming the acting hub principal and the holder it abandoned.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from coordination import claim_state as claim_state_mod
from coordination import claims as claims_mod

from tests.api.coordination_fake_rm import FakeRM, claim_status, install, lease_result, release_result

REPO = "Tools"
ISSUE = 5278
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
def test_release_without_a_token_is_refused_before_github(rm: FakeRM) -> None:
    """No agent+session fallback: a token-less release raises and changes nothing (#5278)."""
    token = _claim()
    with pytest.raises(claims_mod.MissingLeaseTokenError):
        claims_mod.release(REPO, ISSUE, agent=AGENT, session=SESSION, reason="done")
    assert _release_calls(rm) == 0
    row = claim_state_mod.get_store().read(REPO, ISSUE)
    assert row is not None and row.token == token
    # The lease is untouched: its real token still releases it.
    released = claims_mod.release(REPO, ISSUE, agent=AGENT, session=SESSION, reason="done", lease_token=token)
    assert released["released"] is True


@pytest.mark.unit
def test_hub_force_release_closes_the_live_epoch_and_logs_the_event(rm: FakeRM) -> None:
    """The hub closes the current epoch, mirrors as the holder, and leaves one accepted force event."""
    token = _claim()
    result = claims_mod.release(
        REPO,
        ISSUE,
        agent=AGENT,
        session=SESSION,
        reason="agent_bus lease expired",
        force=True,
        holder_principal="operator",
    )
    assert result["released"] is True
    argv = [a for name, a in rm.calls() if name == "release_agent_lease"][0]
    assert argv[argv.index("--agent") + 1] == AGENT
    assert claim_state_mod.get_store().read(REPO, ISSUE) is None
    forced = [e for e in claim_state_mod.get_store().claim_log(REPO, ISSUE) if e["event"] == "force_released"]
    assert [e["outcome"] for e in forced] == ["accepted"]
    assert forced[0]["agent"] == "operator"
    assert forced[0]["token"] == token
    assert forced[0]["abandoned_agent"] == AGENT
    audit = claim_state_mod.get_store().verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent, audit.violations


@pytest.mark.unit
def test_force_release_contract_errors_leave_the_table_untouched(tmp_path: Path) -> None:
    """DbC at the store seam: a blank/wrong-type actor raises; a closed key reports, never revives."""
    store = claim_state_mod.ClaimStateStore(tmp_path / "claims.sqlite3")
    acquired = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    for bad in ("", "   ", 5, True, None):
        with pytest.raises(ValueError):
            store.force_release(REPO, ISSUE, actor=bad)  # type: ignore[arg-type]
    assert store.read(REPO, ISSUE) is not None
    closed = store.force_release(REPO, ISSUE, actor="hub:reaper")
    assert closed == acquired.token
    assert store.read(REPO, ISSUE) is None
    assert store.force_release(REPO, ISSUE, actor="hub:reaper") is None
    events = [(e["event"], e["outcome"]) for e in store.claim_log(REPO, ISSUE)]
    store.close()
    assert events == [
        ("minted", "accepted"),
        ("force_released", "accepted"),
        ("force_released", "rejected"),
    ]


@pytest.mark.unit
def test_force_release_never_retires_a_foreign_epoch_named_for_another_holder(tmp_path: Path) -> None:
    """A force close naming holder A must not retire holder B's live epoch (reviewer finding, #5278).

    Rejected attempts are logged, never silently applied; only the named
    holder's epoch can be force-closed.
    """
    store = claim_state_mod.ClaimStateStore(tmp_path / "claims.sqlite3")
    acquired = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    refused = store.force_release(REPO, ISSUE, actor="hub:reaper", expected_agent="agy", expected_session="agy-lane")
    assert refused is None
    row = store.read(REPO, ISSUE)
    assert row is not None and (row.agent, row.session, row.token) == (AGENT, SESSION, acquired.token)
    for bad_agent, bad_session in (
        (True, SESSION),
        (5, SESSION),
        ("", SESSION),
        ("   ", SESSION),
        (AGENT, True),
        (AGENT, 5.0),
        (AGENT, ""),
        (None, SESSION),
        (AGENT, None),
    ):
        with pytest.raises(ValueError):
            store.force_release(
                REPO,
                ISSUE,
                actor="hub:reaper",
                expected_agent=bad_agent,
                expected_session=bad_session,  # type: ignore[arg-type]
            )
    assert store.read(REPO, ISSUE) is not None
    closed = store.force_release(REPO, ISSUE, actor="hub:reaper", expected_agent=AGENT, expected_session=SESSION)
    assert closed == acquired.token
    assert store.read(REPO, ISSUE) is None
    events = [(e["event"], e["outcome"]) for e in store.claim_log(REPO, ISSUE)]
    store.close()
    assert events == [
        ("minted", "accepted"),
        ("force_released", "rejected"),
        ("force_released", "accepted"),
    ]


@pytest.mark.unit
def test_stale_force_release_cannot_retire_the_successor_epoch(rm: FakeRM) -> None:
    """Reviewer repro: A expires, B acquires, then A's force release must leave B held (#5278)."""
    _claim()
    store = claim_state_mod.get_store()
    store._execute(
        "UPDATE issue_claims SET expires_at = 0 WHERE repo = ? AND kind = 'issue' AND issue = ?",
        (REPO.casefold(), ISSUE),
    )
    successor = store.try_acquire(REPO, ISSUE, agent="agy", session="agy-lane")
    assert successor.acquired and successor.token == 2
    with pytest.raises(claims_mod.StaleLeaseTokenError):
        claims_mod.release(
            REPO,
            ISSUE,
            agent=AGENT,
            session=SESSION,
            reason="agent_bus lease expired",
            force=True,
            holder_principal="hub:reaper",
        )
    assert _release_calls(rm) == 0
    row = store.read(REPO, ISSUE)
    assert row is not None and (row.agent, row.session, row.token) == ("agy", "agy-lane", 2)
    forced = [e for e in store.claim_log(REPO, ISSUE) if e["event"] == "force_released"]
    assert [(e["outcome"], e["abandoned_agent"]) for e in forced] == [("rejected", "agy")]


@pytest.mark.unit
def test_forged_force_event_is_reported_not_trusted(tmp_path: Path) -> None:
    """The lineage audit recomputes from the log: an accepted force entry on an unminted epoch fails it."""
    store = claim_state_mod.ClaimStateStore(tmp_path / "claims.sqlite3")
    store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    store._execute(
        "INSERT INTO claim_decisions (repo, kind, issue, event, outcome, agent, session, token,"
        " predecessor_token, abandoned_agent, abandoned_session, reason, at)"
        " VALUES (?, 'issue', ?, 'force_released', 'accepted', 'intruder', '', 99, 0, NULL, NULL, 'forged', 0)",
        (REPO.casefold(), ISSUE),
    )
    audit = store.verify_claim_lineage(REPO, ISSUE)
    store.close()
    assert not audit.consistent
    assert any("force_released" in violation and "99" in violation for violation in audit.violations)
