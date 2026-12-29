"""Reject malformed stored epochs in operator claims and lineage audits (#5561).

SQLite INTEGER affinity keeps a REAL (1.5) or nonnumeric TEXT value in a
``token`` column. The store must never ``int()``-truncate such a value into a
usable epoch: reads, renewals, takeovers and releases fail closed, leaving
the durable row and the decision log untouched, and the read-only verifier
reports inconsistent evidence instead of throwing or inventing a mint.
Valid zero sentinels (absent-claim decision token, initial predecessor) stay
valid.
"""

from __future__ import annotations

import pytest
from coordination import claim_state

REPO = "Tools"
ISSUE = 77
AGENT, SESSION = "codex", "codex-1"

MALFORMED_TOKENS = [1.5, 2.5, "bogus", 0, -2]


def _store(tmp_path) -> claim_state.ClaimStateStore:
    return claim_state.ClaimStateStore(tmp_path / "claims.sqlite3")


def _corrupt_durable_token(store: claim_state.ClaimStateStore, value: object) -> None:
    store._execute(
        "UPDATE issue_claims SET token = ? WHERE repo = ? AND kind = 'issue' AND issue = ?",
        (value, REPO.casefold(), ISSUE),
    )


def _raw_row(store: claim_state.ClaimStateStore) -> tuple[object, ...]:
    row = store._execute(
        "SELECT agent, session, state, token FROM issue_claims WHERE repo = ? AND kind = 'issue' AND issue = ?",
        (REPO.casefold(), ISSUE),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _setup_malformed(tmp_path, value: object) -> claim_state.ClaimStateStore:
    store = _store(tmp_path)
    assert store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).token == 1
    _corrupt_durable_token(store, value)
    return store


@pytest.mark.unit
@pytest.mark.parametrize("value", MALFORMED_TOKENS)
def test_read_never_returns_a_truncated_epoch(tmp_path, value: object) -> None:
    """A held row with a malformed epoch must not look absent to read() callers."""
    store = _setup_malformed(tmp_path, value)
    with pytest.raises(claim_state.MalformedClaimEpochError):
        store.read(REPO, ISSUE)


@pytest.mark.unit
@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), float("-inf"), b"1", "1", None, 2**63])
def test_stored_epoch_rejects_non_plain_ints(value: object) -> None:
    assert claim_state._stored_epoch(value, allow_zero=True) is None
    assert claim_state._stored_epoch(value, allow_zero=False) is None


@pytest.mark.unit
def test_pre_publish_recheck_stays_closed_on_malformed_held_epoch(tmp_path, monkeypatch) -> None:
    """Fail-open regression: a held malformed row must block publish admission."""
    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    claim_state.reset_claim_state_store()
    try:
        from coordination import cursor_dispatch_lease

        store = claim_state.get_store()
        assert store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).token == 1
        assert (
            cursor_dispatch_lease.pre_publish_lease_recheck(REPO, ISSUE, None, "cursor-agent", claim_session="cursor-1")
            is False
        )
        _corrupt_durable_token(store, 1.5)
        assert (
            cursor_dispatch_lease.pre_publish_lease_recheck(REPO, ISSUE, None, "cursor-agent", claim_session="cursor-1")
            is False
        )
    finally:
        claim_state.reset_claim_state_store()


@pytest.mark.unit
@pytest.mark.parametrize("value", MALFORMED_TOKENS)
def test_release_never_acts_on_a_truncated_epoch(tmp_path, value: object) -> None:
    """A release for the truncated token (1) must not free a 1.5/text row, nor log."""
    store = _setup_malformed(tmp_path, value)
    before_row = _raw_row(store)
    before_log = store.claim_log(REPO, ISSUE)
    assert store.release(REPO, ISSUE, agent=AGENT, session=SESSION, token=1) is False
    assert store.release(REPO, ISSUE, agent=AGENT, session=SESSION) is False
    assert _raw_row(store) == before_row
    assert store.claim_log(REPO, ISSUE) == before_log


@pytest.mark.unit
@pytest.mark.parametrize("value", MALFORMED_TOKENS)
def test_acquire_never_renews_or_takes_over_a_malformed_epoch(tmp_path, value: object) -> None:
    store = _setup_malformed(tmp_path, value)
    before_row = _raw_row(store)
    before_log = store.claim_log(REPO, ISSUE)
    # Same-holder renewal.
    assert not store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).acquired
    # Expected-token renewal.
    assert not store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION, expected_token=1).acquired
    # Takeover after expiry.
    store._execute(
        "UPDATE issue_claims SET expires_at = 1 WHERE repo = ? AND kind = 'issue' AND issue = ?",
        (REPO.casefold(), ISSUE),
    )
    expired_row = _raw_row(store)
    assert not store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1").acquired
    assert _raw_row(store) == expired_row
    assert _raw_row(store)[0:3] == before_row[0:3]
    assert store.claim_log(REPO, ISSUE) == before_log


@pytest.mark.unit
@pytest.mark.parametrize("value", MALFORMED_TOKENS)
def test_force_release_never_acts_on_a_malformed_epoch(tmp_path, value: object) -> None:
    store = _setup_malformed(tmp_path, value)
    before_row = _raw_row(store)
    before_log = store.claim_log(REPO, ISSUE)
    assert store.force_release(REPO, ISSUE, actor="hub") is None
    assert _raw_row(store) == before_row
    assert store.claim_log(REPO, ISSUE) == before_log


@pytest.mark.unit
@pytest.mark.parametrize("value", MALFORMED_TOKENS)
def test_verifier_reports_malformed_durable_token_without_throwing(tmp_path, value: object) -> None:
    store = _setup_malformed(tmp_path, value)
    audit = store.verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent is False
    assert audit.minted_tokens == (1,)
    assert any("durable" in violation for violation in audit.violations)


@pytest.mark.unit
@pytest.mark.parametrize("column", ["token", "predecessor_token"])
@pytest.mark.parametrize("value", [1.5, "bogus", -1])
def test_verifier_reports_malformed_decision_epoch_without_inventing_a_mint(
    tmp_path, column: str, value: object
) -> None:
    store = _store(tmp_path)
    assert store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).token == 1
    store._execute(f"UPDATE claim_decisions SET {column} = ?", (value,))
    audit = store.verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent is False
    assert audit.minted_tokens == ()
    assert any("malformed" in violation for violation in audit.violations)


@pytest.mark.unit
def test_verifier_reports_malformed_rejected_decision_token(tmp_path) -> None:
    store = _store(tmp_path)
    assert store.release(REPO, ISSUE, agent=AGENT, session=SESSION) is False  # absent, token 0 sentinel
    store._execute("UPDATE claim_decisions SET token = 1.5")
    audit = store.verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent is False
    assert audit.minted_tokens == ()


@pytest.mark.unit
def test_zero_sentinels_and_valid_lineage_stay_consistent(tmp_path) -> None:
    """Absent-claim token 0 and initial predecessor 0 are valid; paging still works."""
    store = _store(tmp_path)
    assert store.release(REPO, ISSUE, agent=AGENT, session=SESSION) is False
    assert store.verify_claim_lineage(REPO, ISSUE).consistent is True
    first = store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION)
    assert first.token == 1
    assert store.release(REPO, ISSUE, agent=AGENT, session=SESSION, token=1) is True
    audit = store.verify_claim_lineage(REPO, ISSUE, limit=1)
    assert audit.consistent is True
    assert audit.minted_tokens == (1,)
