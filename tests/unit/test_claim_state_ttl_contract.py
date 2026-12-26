"""TTL contract for ClaimStateStore.try_acquire: invalid TTLs must not mint a claim that is instantly stealable."""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from coordination import claim_state
from coordination.claim_state import ClaimStateStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ClaimStateStore]:
    s = ClaimStateStore(tmp_path / "claims.sqlite3")
    yield s
    s.close()


@pytest.mark.parametrize("bad_ttl", [0, -5.0, float("nan"), float("inf"), float("-inf")])
def test_try_acquire_rejects_non_positive_or_non_finite_ttl(store: ClaimStateStore, bad_ttl: float) -> None:
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 1, agent="a", session="s1", reserve_ttl_s=bad_ttl)
    # Nothing was written: a later valid acquire by someone else succeeds cleanly.
    assert store.read("o/r", 1) is None
    assert store.try_acquire("o/r", 1, agent="b", session="s2", reserve_ttl_s=60).acquired


def test_zero_ttl_claim_is_not_stealable_regression(store: ClaimStateStore) -> None:
    """Before the fix a 0s TTL 'acquired' but a rival immediately took the claim."""
    try:
        first = store.try_acquire("o/r", 2, agent="a", session="s1", reserve_ttl_s=0)
    except ValueError:
        return
    rival = store.try_acquire("o/r", 2, agent="b", session="s2", reserve_ttl_s=60)
    assert not (first.acquired and rival.acquired), "two holders both won the same claim"


def test_env_ttl_invalid_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAIM_STATE_CAS_TTL_S", "garbage")
    assert claim_state.cas_reserve_ttl_seconds() == 300.0
    monkeypatch.setenv("CLAIM_STATE_CAS_TTL_S", "-1")
    assert claim_state.cas_reserve_ttl_seconds() == 300.0


@pytest.mark.parametrize("prior", ["fresh", "renew", "released", "expired"])
def test_zero_effective_duration_preserves_claim_and_log(
    store: ClaimStateStore, monkeypatch: pytest.MonkeyPatch, prior: str
) -> None:
    now = 1_800_000_000.0
    monkeypatch.setattr(claim_state, "time", SimpleNamespace(time=lambda: now))
    if prior != "fresh":
        first = store.try_acquire("o/r", 3, agent="a", session="s1", reserve_ttl_s=10)
        assert first.token == 1
        if prior == "released":
            assert store.release("o/r", 3, agent="a", session="s1", token=first.token)
        elif prior == "expired":
            now += 10

    before = store.read("o/r", 3)
    log = store.claim_log("o/r", 3)
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 3, agent="a", session="s1", reserve_ttl_s=1e-9)
    assert store.read("o/r", 3) == before
    assert store.claim_log("o/r", 3) == log

    rival = store.try_acquire("o/r", 3, agent="b", session="s2", reserve_ttl_s=math.ulp(now))
    if prior == "renew":
        assert not rival.acquired
    else:
        assert rival.acquired and rival.token == (1 if prior == "fresh" else 2)
        assert not store.try_acquire("o/r", 3, agent="a", session="s1").acquired


def test_ineffective_env_duration_uses_safe_default(store: ClaimStateStore, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_800_000_000.0
    monkeypatch.setattr(claim_state, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setenv("CLAIM_STATE_CAS_TTL_S", "1e-9")
    assert store.try_acquire("o/r", 4, agent="a", session="s1").acquired
    row = store.read("o/r", 4)
    assert row is not None and row.expires_at == now + 300
    assert not store.try_acquire("o/r", 4, agent="b", session="s2").acquired


def test_deadline_uses_clock_after_writer_admission(store: ClaimStateStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cross a power of two during BEGIN, where the clock's floating-point spacing doubles."""
    now = float(2**30 - 1)
    ttl = math.ulp(now)

    def admit(sql: str) -> None:
        nonlocal now
        if sql == "BEGIN IMMEDIATE":
            now += 1

    monkeypatch.setattr(claim_state, "time", SimpleNamespace(time=lambda: now))
    store._db.set_trace_callback(admit)
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("o/r", 5, agent="a", session="s1", reserve_ttl_s=ttl)
    assert store.claim_log("o/r", 5) == []
    assert store.read("o/r", 5) is None
