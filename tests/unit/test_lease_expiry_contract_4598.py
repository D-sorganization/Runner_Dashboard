"""One epoch-fenced heartbeat-TTL contract for presence, claims, and lane holds (#4598).

Presence (hub and board replay), claims (CAS store), job leases, and lane holds each
grew their own TTL comparison. This pins the shared contract they must all use and
the fencing rule that makes it an epoch fence rather than a plain timeout: a late
heartbeat or replayed event for a dead epoch can never revive the owner.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from coordination import board_pagination, claim_state, hub_sessions
from coordination.lease_expiry import LeaseExpiredError, is_expired, is_stale_event, parse_expires, require_live

_DEADLINE = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


@pytest.mark.unit
def test_parse_expires_accepts_iso_epoch_and_datetime_and_treats_blank_as_no_deadline() -> None:
    assert parse_expires("2026-11-16T12:00:00Z") == _DEADLINE.timestamp()
    assert parse_expires("2026-11-16T12:00:00+00:00") == _DEADLINE.timestamp()
    assert parse_expires("2026-11-16T13:00:00+01:00") == _DEADLINE.timestamp()
    assert parse_expires(_DEADLINE.timestamp()) == _DEADLINE.timestamp()
    assert parse_expires(_DEADLINE) == _DEADLINE.timestamp()
    assert parse_expires(None) is None
    assert parse_expires("   ") is None


@pytest.mark.unit
def test_parse_expires_rejects_malformed_deadlines_instead_of_silently_never_expiring() -> None:
    with pytest.raises(ValueError):
        parse_expires("not-a-time")


@pytest.mark.unit
def test_a_deadline_is_dead_at_its_own_boundary_and_a_missing_deadline_never_expires() -> None:
    at = _DEADLINE.timestamp()
    assert not is_expired("2026-11-16T12:00:00Z", now=at - 0.001)
    assert is_expired("2026-11-16T12:00:00Z", now=at)
    assert is_expired("2026-11-16T12:00:00Z", now=at + 60)
    assert not is_expired(None, now=at + 10**9)


@pytest.mark.unit
def test_require_live_admits_a_live_deadline_and_refuses_an_expired_one() -> None:
    at = _DEADLINE.timestamp()
    require_live(_DEADLINE, now=at - 1, what="presence")
    with pytest.raises(LeaseExpiredError):
        require_live(_DEADLINE, now=at, what="presence")


@pytest.mark.unit
def test_event_time_fence_rejects_only_strictly_older_events() -> None:
    assert is_stale_event(1.0, 2.0)
    assert not is_stale_event(2.0, 2.0)
    assert not is_stale_event(3.0, 2.0)


@pytest.fixture(autouse=True)
def _clean_hub() -> None:
    hub_sessions.reset_hub_sessions()
    yield
    hub_sessions.reset_hub_sessions()


def _iso(offset_s: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=offset_s)).isoformat().replace("+00:00", "Z")


def _hub_row(session: str, *, expires: str, epoch: int | None = None, started_at: str = "2026-12-07T09:00:00Z"):
    return {
        "session": session,
        "role": "cursor",
        "provider": "cursor",
        "machine": "cloud",
        "repo": "Tools",
        "target": "",
        "expires": expires,
        "agent": "cursor",
        "issue": 0,
        "branch": "",
        "paths": [],
        "goals": {},
        "started_at": started_at,
        "epoch": epoch,
    }


@pytest.mark.unit
def test_live_hub_heartbeat_renews_without_rewriting_epoch_or_session_start() -> None:
    first = hub_sessions.upsert(_hub_row("cursor-a", expires=_iso(60)))
    assert first["epoch"] == 1
    later = _iso(120)
    again = hub_sessions.upsert(_hub_row("cursor-a", expires=later, epoch=first["epoch"], started_at=_iso(0)))
    assert again["epoch"] == first["epoch"]
    assert again["started_at"] == first["started_at"]
    assert again["expires"] == later


@pytest.mark.unit
def test_live_hub_heartbeat_without_an_epoch_still_renews_for_legacy_clients() -> None:
    first = hub_sessions.upsert(_hub_row("cursor-b", expires=_iso(60)))
    again = hub_sessions.upsert(_hub_row("cursor-b", expires=_iso(120)))
    assert again["epoch"] == first["epoch"]


@pytest.mark.unit
def test_late_heartbeat_carrying_a_dead_epoch_cannot_revive_a_pruned_session() -> None:
    dead = hub_sessions.upsert(_hub_row("cursor-c", expires=_iso(-1)))
    assert hub_sessions.list_sessions() == []  # TTL elapsed: the session is pruned
    with pytest.raises(LeaseExpiredError):
        hub_sessions.upsert(_hub_row("cursor-c", expires=_iso(600), epoch=dead["epoch"]))
    assert hub_sessions.list_sessions() == []


@pytest.mark.unit
def test_registering_after_expiry_starts_a_new_epoch() -> None:
    dead = hub_sessions.upsert(_hub_row("cursor-d", expires=_iso(-1)))
    hub_sessions.list_sessions()  # prune records the dead epoch's high-water mark
    fresh = hub_sessions.upsert(_hub_row("cursor-d", expires=_iso(600)))
    assert fresh["epoch"] == dead["epoch"] + 1
    assert [s["session"] for s in hub_sessions.list_sessions()] == ["cursor-d"]


@pytest.mark.unit
def test_heartbeat_from_a_foreign_epoch_cannot_renew_a_live_session() -> None:
    live = hub_sessions.upsert(_hub_row("cursor-e", expires=_iso(600)))
    with pytest.raises(LeaseExpiredError):
        hub_sessions.upsert(_hub_row("cursor-e", expires=_iso(600), epoch=live["epoch"] + 1))
    assert hub_sessions.list_sessions()[0]["epoch"] == live["epoch"]


@pytest.mark.unit
def test_same_holder_acquire_after_its_ttl_is_a_new_epoch_not_a_late_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1_800_000_000.0]
    monkeypatch.setattr(claim_state.time, "time", lambda: clock[0])
    store = claim_state.ClaimStateStore(tmp_path / "claims.sqlite3")
    first = store.try_acquire("Tools", 4598, agent="cursor", session="cursor-a", reserve_ttl_s=60)
    assert first.acquired and not first.renewed
    clock[0] += 30
    heartbeat = store.try_acquire("Tools", 4598, agent="cursor", session="cursor-a", reserve_ttl_s=60)
    assert heartbeat.acquired and heartbeat.renewed
    clock[0] += 60  # exactly at the renewed deadline: now >= expires_at
    late = store.try_acquire("Tools", 4598, agent="cursor", session="cursor-a", reserve_ttl_s=60)
    assert late.acquired and not late.renewed


@pytest.mark.unit
def test_expired_claim_owner_loses_the_race_to_a_rival_and_is_not_renewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1_800_000_000.0]
    monkeypatch.setattr(claim_state.time, "time", lambda: clock[0])
    store = claim_state.ClaimStateStore(tmp_path / "claims.sqlite3")
    assert store.try_acquire("Tools", 42, agent="cursor", session="cursor-a", reserve_ttl_s=60).acquired
    clock[0] += 90  # past the reservation: the old owner's epoch is dead
    rival = store.try_acquire("Tools", 42, agent="codex", session="codex-b", reserve_ttl_s=60)
    assert rival.acquired and not rival.renewed
    late = store.try_acquire("Tools", 42, agent="cursor", session="cursor-a", reserve_ttl_s=60)
    assert not late.acquired
    assert late.holder_session == "codex-b"


@pytest.mark.unit
def test_replayed_presence_past_its_deadline_binds_the_owner_but_is_not_active() -> None:
    ref_now = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
    st: dict = {
        "active": {},
        "owners": {},
        "released": set(),
        "messages": [],
        "acks": set(),
        "replay_w": [],
        "live_c": [],
        "read_w": [],
        "rejected": {},
        "release_uncertain": set(),
    }
    expired = {"session": "cursor-f", "repo": "Tools", "kind": "presence", "expires": "2026-11-16T11:59:59Z"}
    board_pagination._apply_event(expired, "cursor", ref_now, st)
    assert "cursor-f" in st["owners"]
    assert st["active"] == {}
    live = {**expired, "expires": "2026-11-16T12:00:01Z"}
    board_pagination._apply_event(live, "cursor", ref_now, st)
    assert "cursor-f" in st["active"]
