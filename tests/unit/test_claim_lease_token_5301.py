"""Issue leases carry an atomically minted token that fences a stale release (#5301)."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from coordination import claim_state as claim_state_mod
from coordination import claims as claims_mod

from tests.api.coordination_fake_rm import FakeRM, claim_status, install, lease_result, release_result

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


def _release(token: int | None) -> dict[str, object]:
    return claims_mod.release(REPO, ISSUE, agent=AGENT, session=SESSION, reason="done", lease_token=token)


def _expire() -> None:
    claim_state_mod.get_store()._execute("UPDATE issue_claims SET expires_at = 1")


def _release_calls(rm: FakeRM) -> int:
    return sum(name == "release_agent_lease" for name, _argv in rm.calls())


@pytest.mark.unit
def test_stale_token_cannot_release_a_newer_lease(rm: FakeRM) -> None:
    """Same agent and session, newer lease: the old token is refused before GitHub is touched."""
    stale = _claim()
    _expire()
    current = _claim()
    assert current > stale
    with pytest.raises(claims_mod.StaleLeaseTokenError):
        _release(stale)
    assert _release_calls(rm) == 0
    row = claim_state_mod.get_store().read(REPO, ISSUE)
    assert row is not None and row.token == current
    assert _release(current)["released"] is True
    assert claim_state_mod.get_store().read(REPO, ISSUE) is None


@pytest.mark.unit
def test_renewal_keeps_the_token_and_release_retires_it(rm: FakeRM) -> None:
    first = _claim()
    assert _claim() == first
    _release(first)
    with pytest.raises(claims_mod.StaleLeaseTokenError):
        _release(first)
    assert _claim() > first


@pytest.mark.unit
def test_release_without_a_token_needs_the_hub_force_path(rm: FakeRM) -> None:
    """#5278 retired the agent+session fallback: only a hub force close works token-less."""
    _claim()
    with pytest.raises(claims_mod.MissingLeaseTokenError):
        _release(None)
    assert _release_calls(rm) == 0
    assert claim_state_mod.get_store().read(REPO, ISSUE) is not None
    assert claims_mod.release(REPO, ISSUE, agent=AGENT, session=SESSION, reason="done", force=True)["released"] is True
    assert claim_state_mod.get_store().read(REPO, ISSUE) is None


@pytest.mark.unit
def test_racing_connections_mint_one_token(tmp_path: Path) -> None:
    """Two stores on one database stand in for two hub processes taking over an expired lease."""
    path = tmp_path / "claims.sqlite3"
    stores = [claim_state_mod.ClaimStateStore(path) for _ in range(2)]
    old = stores[0].try_acquire(REPO, ISSUE, agent=AGENT, session="codex-old")
    stores[0]._execute("UPDATE issue_claims SET expires_at = 1")
    barrier = threading.Barrier(2)
    results: list[claim_state_mod.AcquireResult] = []

    def race(index: int) -> None:
        barrier.wait(5)
        results.append(stores[index].try_acquire(REPO, ISSUE, agent=AGENT, session=f"codex-{index}"))

    threads = [threading.Thread(target=race, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    for store in stores:
        store.close()
    assert [r.token for r in results if r.acquired] == [old.token + 1]
    assert [r.token for r in results if not r.acquired] == [0]


@pytest.mark.unit
def test_existing_database_gains_a_usable_token(tmp_path: Path) -> None:
    path = tmp_path / "claims.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE issue_claims (repo TEXT NOT NULL, issue INTEGER NOT NULL, agent TEXT NOT NULL,"
            " session TEXT NOT NULL, state TEXT NOT NULL, updated_at REAL NOT NULL, expires_at REAL,"
            " PRIMARY KEY (repo, issue))"
        )
        db.execute(
            "INSERT INTO issue_claims VALUES (?, ?, ?, ?, 'held', 1, 9999999999)",
            (REPO.casefold(), ISSUE, AGENT, SESSION),
        )
    db.close()
    store = claim_state_mod.ClaimStateStore(path)
    renewed = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    store.close()
    assert renewed.renewed and renewed.token > 0
