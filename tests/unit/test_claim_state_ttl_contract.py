"""TTL contract for ClaimStateStore.try_acquire: invalid TTLs must not mint a claim that is instantly stealable."""

from __future__ import annotations

import pytest
from coordination.claim_state import ClaimStateStore, holder_status_from_row


@pytest.fixture
def store(tmp_path):
    s = ClaimStateStore(tmp_path / "claims.sqlite3")
    yield s
    s.close()


@pytest.mark.parametrize("bad_ttl", [0, -5.0, float("nan"), float("inf"), float("-inf")])
def test_try_acquire_rejects_non_positive_or_non_finite_ttl(store, bad_ttl):
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 1, agent="a", session="s1", reserve_ttl_s=bad_ttl)
    # Nothing was written: a later valid acquire by someone else succeeds cleanly.
    assert store.read("o/r", 1) is None
    assert store.try_acquire("o/r", 1, agent="b", session="s2", reserve_ttl_s=60).acquired


def test_zero_ttl_claim_is_not_stealable_regression(store):
    """Before the fix a 0s TTL 'acquired' but a rival immediately took the claim."""
    try:
        first = store.try_acquire("o/r", 2, agent="a", session="s1", reserve_ttl_s=0)
    except ValueError:
        return
    rival = store.try_acquire("o/r", 2, agent="b", session="s2", reserve_ttl_s=60)
    assert not (first.acquired and rival.acquired), "two holders both won the same claim"


# --- #5454: TTLs that cannot produce a finite future deadline at the sampled clock ---

_FROZEN_NOW = 1_800_000_000.0
# At 1.8e9 the float spacing is ~2.4e-7, so 1e-9 rounds back to the same instant.
_UNREPRESENTABLE_TTL = 1e-9


@pytest.fixture
def clock(monkeypatch):
    from coordination import claim_state

    frozen = [_FROZEN_NOW]
    monkeypatch.setattr(claim_state.time, "time", lambda: frozen[0])
    return frozen


def test_unrepresentable_ttl_fresh_acquire_rejected_and_writes_nothing(store, clock):
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 10, agent="a", session="s1", reserve_ttl_s=_UNREPRESENTABLE_TTL)
    assert store.read("o/r", 10) is None
    assert store.claim_log("o/r", 10) == []
    # A rival at the same clock instant can still mint cleanly with a valid TTL.
    assert store.try_acquire("o/r", 10, agent="b", session="s2", reserve_ttl_s=60).acquired


def test_unrepresentable_ttl_renewal_keeps_valid_reservation(store, clock):
    first = store.try_acquire("o/r", 11, agent="a", session="s1", reserve_ttl_s=60)
    assert first.acquired
    before = store.read("o/r", 11)
    log_before = store.claim_log("o/r", 11)
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 11, agent="a", session="s1", reserve_ttl_s=_UNREPRESENTABLE_TTL)
    after = store.read("o/r", 11)
    assert after == before
    assert after is not None and after.token == first.token
    assert store.claim_log("o/r", 11) == log_before
    # The valid reservation was not replaced with a dead one: a rival is still refused.
    rival = store.try_acquire("o/r", 11, agent="b", session="s2", reserve_ttl_s=60)
    assert not rival.acquired


def test_unrepresentable_ttl_reclaim_rejected_and_leaves_row_unchanged(store, clock):
    first = store.try_acquire("o/r", 12, agent="a", session="s1", reserve_ttl_s=60)
    assert first.acquired
    before = store.read("o/r", 12)
    log_before = store.claim_log("o/r", 12)
    clock[0] += 120  # past the reservation: the old epoch is reclaimable
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 12, agent="b", session="s2", reserve_ttl_s=_UNREPRESENTABLE_TTL)
    assert store.read("o/r", 12) == before
    assert store.claim_log("o/r", 12) == log_before


def test_representable_fractional_ttl_acquires_and_blocks_rival(store, clock):
    result = store.try_acquire("o/r", 13, agent="a", session="s1", reserve_ttl_s=1e-6)
    assert result.acquired
    row = store.read("o/r", 13)
    assert row is not None and row.expires_at is not None and row.expires_at > clock[0]
    rival = store.try_acquire("o/r", 13, agent="b", session="s2", reserve_ttl_s=60)
    assert not rival.acquired


@pytest.mark.parametrize("bad_ttl", [True, "60", object()])
def test_try_acquire_rejects_wrong_type_ttl(store, bad_ttl):
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 14, agent="a", session="s1", reserve_ttl_s=bad_ttl)
    assert store.read("o/r", 14) is None


def test_env_ttl_unrepresentable_at_clock_falls_back(store, clock, monkeypatch):
    monkeypatch.setenv("CLAIM_STATE_CAS_TTL_S", "1e-9")
    result = store.try_acquire("o/r", 15, agent="a", session="s1")
    assert result.acquired
    row = store.read("o/r", 15)
    assert row is not None and row.expires_at is not None
    assert row.expires_at == clock[0] + 300.0


def test_env_ttl_invalid_falls_back_to_default(monkeypatch):
    from coordination import claim_state

    monkeypatch.setenv("CLAIM_STATE_CAS_TTL_S", "garbage")
    assert claim_state.cas_reserve_ttl_seconds() == 300.0
    monkeypatch.setenv("CLAIM_STATE_CAS_TTL_S", "-1")
    assert claim_state.cas_reserve_ttl_seconds() == 300.0


@pytest.mark.parametrize("phase", ["mint", "renew", "reclaim"])
@pytest.mark.parametrize("ttl", [1e12, 1e100, pytest.param(10**400, id="int-overflow")])
def test_out_of_range_utc_deadline_preserves_claim_and_log(
    store: ClaimStateStore, clock: list[float], phase: str, ttl: float
) -> None:
    if phase != "mint":
        assert store.try_acquire("o/r", 16, agent="a", session="s1", reserve_ttl_s=60).acquired
    if phase == "reclaim":
        clock[0] += 60
    before = store.read("o/r", 16)
    log = store.claim_log("o/r", 16)

    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 16, agent="a", session="s1", reserve_ttl_s=ttl)

    assert store.read("o/r", 16) == before
    assert store.claim_log("o/r", 16) == log


@pytest.mark.parametrize("legacy", [False, True])
def test_unformattable_env_deadline_uses_fallback_for_reader_and_rival(
    store: ClaimStateStore, clock: list[float], monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    monkeypatch.setenv("CLAIM_STATE_CAS_TTL_S", "1e12")
    assert store.try_acquire("o/r", 17, agent="a", session="s1").acquired
    if legacy:
        store._execute("UPDATE issue_claims SET expires_at = NULL")
    expected = clock[0] + 300
    clock[0] += 299
    row = store.read("o/r", 17)
    assert row is not None and row.expires_at == expected
    rival = store.try_acquire("o/r", 17, agent="b", session="s2")
    assert not rival.acquired and rival.holder_expires_at == expected
    assert holder_status_from_row("o/r", 17, rival)["expires_at"] == "2027-01-15T08:05:00+00:00"
    clock[0] += 1
    assert store.try_acquire("o/r", 17, agent="b", session="s2").token == 2


@pytest.mark.parametrize("deadline", [1e12, 1e100])
def test_existing_far_future_deadline_keeps_holder_and_reports_unknown_expiry(
    store: ClaimStateStore, clock: list[float], deadline: float
) -> None:
    assert store.try_acquire("o/r", 18, agent="a", session="s1").acquired
    store._execute("UPDATE issue_claims SET expires_at = ?", (deadline,))
    before = store.read("o/r", 18)
    rival = store.try_acquire("o/r", 18, agent="b", session="s2")
    assert not rival.acquired
    status = holder_status_from_row("o/r", 18, rival)
    assert status["held"] and status["expires_at"] is None
    assert (status["agent"], status["session"]) == ("a", "s1")
    assert store.read("o/r", 18) == before
