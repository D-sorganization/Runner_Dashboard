"""Atomic tokened issue leases (#5301, panel th_05d640687afb order 1).

The SQLite CAS row is the authoritative hold. A claim mints an opaque lease
token; renewal and release by a token holder must present that token, so a
stale epoch (same agent+session reacquired after expiry) cannot release or
renew the current epoch's lease. Legacy rows/callers without a token keep the
agent+session rule; a token is minted on their next renewal.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from coordination import claim_state
from coordination.claim_state import ClaimStateStore


@pytest.fixture
def store(tmp_path: Path):
    s = ClaimStateStore(tmp_path / "claims.sqlite3")
    yield s
    s.close()


@pytest.mark.unit
def test_acquire_mints_token_and_rival_gets_none(store: ClaimStateStore) -> None:
    first = store.try_acquire("Tools", 1, agent="codex", session="codex-1")
    assert first.acquired and first.lease_token
    row = store.read("Tools", 1)
    assert row is not None and row.lease_token == first.lease_token
    rival = store.try_acquire("Tools", 1, agent="jules", session="jules-1")
    assert not rival.acquired and rival.lease_token == ""


@pytest.mark.unit
def test_renewal_keeps_token_and_wrong_token_is_refused(store: ClaimStateStore) -> None:
    first = store.try_acquire("Tools", 2, agent="codex", session="codex-1")
    renewed = store.try_acquire("Tools", 2, agent="codex", session="codex-1")
    assert renewed.acquired and renewed.lease_token == first.lease_token
    ok = store.try_acquire("Tools", 2, agent="codex", session="codex-1", lease_token=first.lease_token)
    assert ok.acquired and ok.lease_token == first.lease_token
    stale = store.try_acquire("Tools", 2, agent="codex", session="codex-1", lease_token="stale-token-00000001")
    assert not stale.acquired and stale.lease_token == ""


@pytest.mark.unit
def test_release_requires_current_token_when_one_is_presented(store: ClaimStateStore) -> None:
    first = store.try_acquire("Tools", 3, agent="codex", session="codex-1")
    assert not store.release("Tools", 3, agent="codex", session="codex-1", lease_token="wrong-token-00000001")
    assert store.read("Tools", 3) is not None
    assert store.release("Tools", 3, agent="codex", session="codex-1", lease_token=first.lease_token)
    assert store.read("Tools", 3) is None


@pytest.mark.unit
def test_release_without_token_keeps_legacy_agent_session_rule(store: ClaimStateStore) -> None:
    assert store.try_acquire("Tools", 4, agent="codex", session="codex-1").acquired
    assert store.release("Tools", 4, agent="codex", session="codex-1")
    assert store.read("Tools", 4) is None


@pytest.mark.unit
def test_expired_same_holder_takeover_rotates_token(store: ClaimStateStore, monkeypatch: pytest.MonkeyPatch) -> None:
    first = store.try_acquire("Tools", 5, agent="codex", session="codex-1", reserve_ttl_s=60)
    real_now = claim_state.time.time()
    monkeypatch.setattr(claim_state.time, "time", lambda: real_now + 3600)
    second = store.try_acquire("Tools", 5, agent="codex", session="codex-1", reserve_ttl_s=60)
    assert second.acquired and second.lease_token and second.lease_token != first.lease_token
    # Stale epoch token cannot release the current epoch.
    assert not store.release("Tools", 5, agent="codex", session="codex-1", lease_token=first.lease_token)
    assert store.release("Tools", 5, agent="codex", session="codex-1", lease_token=second.lease_token)


@pytest.mark.unit
@pytest.mark.parametrize("bad_token", [True, 123, "", "   ", "has space", "x" * 257, "new\nline"])
def test_try_acquire_rejects_malformed_lease_token(store: ClaimStateStore, bad_token: Any) -> None:
    with pytest.raises(ValueError, match="lease_token"):
        store.try_acquire("Tools", 6, agent="codex", session="codex-1", lease_token=bad_token)  # type: ignore[arg-type]
    assert store.read("Tools", 6) is None


@pytest.mark.unit
@pytest.mark.parametrize("bad_ttl", [True, False, "60"])
def test_try_acquire_rejects_wrong_type_ttl(store: ClaimStateStore, bad_ttl: Any) -> None:
    with pytest.raises(ValueError, match="reserve_ttl_s"):
        store.try_acquire("Tools", 7, agent="codex", session="codex-1", reserve_ttl_s=bad_ttl)


@pytest.mark.unit
def test_supplied_token_is_never_adopted_for_a_new_epoch(store: ClaimStateStore) -> None:
    res = store.try_acquire("Tools", 8, agent="codex", session="codex-1", lease_token="client-token-000000001")
    assert res.acquired and res.lease_token and res.lease_token != "client-token-000000001"


@pytest.mark.unit
def test_expired_takeover_presenting_stale_token_mints_fresh_one(
    store: ClaimStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = store.try_acquire("Tools", 9, agent="codex", session="codex-1", reserve_ttl_s=60)
    real_now = claim_state.time.time()
    monkeypatch.setattr(claim_state.time, "time", lambda: real_now + 3600)
    second = store.try_acquire(
        "Tools", 9, agent="codex", session="codex-1", reserve_ttl_s=60, lease_token=first.lease_token
    )
    assert second.acquired and second.lease_token != first.lease_token
    assert not store.release("Tools", 9, agent="codex", session="codex-1", lease_token=first.lease_token)


@pytest.mark.unit
def test_reacquire_after_release_presenting_old_token_mints_fresh_one(store: ClaimStateStore) -> None:
    first = store.try_acquire("Tools", 10, agent="codex", session="codex-1")
    assert store.release("Tools", 10, agent="codex", session="codex-1", lease_token=first.lease_token)
    second = store.try_acquire("Tools", 10, agent="jules", session="jules-1", lease_token=first.lease_token)
    assert second.acquired and second.lease_token != first.lease_token


@pytest.mark.unit
def test_claim_returns_lease_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordination import claims  # noqa: PLC0415

    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    claims.reset_locks()

    def fake_check(repo: str, issue: int) -> dict[str, Any]:
        return {"available": True, "held": False, "agent": "", "session": "", "reason": "", "expires_at": None}

    def fake_post(repo: str, issue: int, agent: str, session: str, intent: str) -> dict[str, Any]:
        return {"result": {"ok": True, "receipt": "r-1", "comment_posted": True, "errors": []}, "warnings": []}

    monkeypatch.setattr(claims, "check", fake_check)
    monkeypatch.setattr(claims, "_post", fake_post)
    out = claims.claim("Tools", 12, agent="codex", session="codex-1", intent="implement")
    assert out["claimed"] is True and out["lease_token"]
    claims.reset_locks()


@pytest.mark.unit
@pytest.mark.parametrize("bad_token", [True, 123, "has space", "x" * 257])
def test_claim_body_rejects_malformed_token(bad_token: Any) -> None:
    from coordination.models import ClaimBody, ClaimReleaseBody  # noqa: PLC0415
    from pydantic import ValidationError  # noqa: PLC0415

    with pytest.raises(ValidationError):
        ClaimBody(repo="Tools", issue=1, session="codex-1", lease_token=bad_token)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ClaimReleaseBody(repo="Tools", issue=1, session="codex-1", lease_token=bad_token)  # type: ignore[arg-type]
