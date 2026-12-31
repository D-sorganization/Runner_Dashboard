"""#4270 B-10: the agent-bus reaper recovers a dead agent's claims truthfully.

The RM lease is keyed by the fleet agent (``claim:<agent>``), not by the bus
role a session registered with. Releasing with the role is refused by RM, so a
dead session's claim was retried every tick forever and never recovered.
"""

from __future__ import annotations

import logging
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from agent_bus import reaper, store_ops
from agent_bus.reaper_stats import reset_reaper_stats_for_tests, snapshot
from agent_bus.store import AgentBusStore
from coordination import claim_state
from coordination import claims as claims_mod
from coordination.board import RMScriptError
from coordination.rm_scripts import ScriptResult
from identity import Principal

from staff import store as staff_store_mod

SESSION = "claude-node-b-20261112-b10"
ROLE = "issue-remediator"
LEASE_AGENT = "claude"
REPO = "Tools"


class FakeLeases:
    """RM stand-in: a release succeeds only for the exact holder agent and session."""

    def __init__(self) -> None:
        self.holders: dict[tuple[str, int], tuple[str, str]] = {}
        self.available = True
        self.release_calls: list[dict[str, Any]] = []

    def check(self, repo: str, issue: int) -> dict[str, Any]:
        if not self.available:
            return {"available": False, "reason": "gh timeout", "held": None}
        agent, session = self.holders.get((repo, issue), ("", ""))
        return {
            "available": True,
            "held": bool(agent),
            "agent": agent,
            "session": session,
            "reason": "active lease" if agent else "",
            "expires_at": None,
        }

    def release(self, repo: str, issue: int, *, agent: str, session: str, reason: str, **_kw: Any) -> dict[str, Any]:
        self.release_calls.append({"repo": repo, "issue": issue, "agent": agent, "session": session})
        if self.holders.get((repo, issue)) != (agent, session):
            raise RMScriptError("release_agent_lease failed: Release requires the current lease's exact agent")
        del self.holders[(repo, issue)]
        return {"released": True, "result": {}, "warnings": []}


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "runs.sqlite3"))
    staff_store_mod.reset_store()
    reset_reaper_stats_for_tests()
    return tmp_path / "bus.sqlite3"


@pytest.fixture
def bus(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentBusStore:
    store = AgentBusStore(db_path)
    monkeypatch.setattr(reaper, "get_store", lambda: store)
    return store


@pytest.fixture
def leases(monkeypatch: pytest.MonkeyPatch) -> FakeLeases:
    fake = FakeLeases()
    monkeypatch.setattr(claims_mod, "check", fake.check)
    monkeypatch.setattr(claims_mod, "release", fake.release)
    monkeypatch.setattr(reaper.coordination_jobs, "sweep_expired_job_claims", lambda: {"released": 0, "errors": []})
    return fake


def _dead_session_with_claims(bus: AgentBusStore, *issues: int) -> None:
    bus.register(
        session_id=SESSION,
        role=ROLE,
        provider=LEASE_AGENT,
        node="node-b",
        principal=Principal(id="agent-fleet", type="bot", name="fleet", roles=["bot"]),
        lease_seconds=600,
        mint_token=False,
    )
    for issue in issues:
        bus.track_claim(SESSION, ROLE, REPO, issue)
    bus.expire_session(SESSION)


def _reap() -> dict[str, int]:
    return reaper.reap_once(allows_reap=lambda _node: True)


@pytest.mark.unit
def test_reaper_releases_with_the_lease_holder_agent_not_the_bus_role(bus: AgentBusStore, leases: FakeLeases) -> None:
    leases.holders[(REPO, 11)] = (LEASE_AGENT, SESSION)
    _dead_session_with_claims(bus, 11)

    result = _reap()

    assert [call["agent"] for call in leases.release_calls] == [LEASE_AGENT]
    assert result["released_claims"] == 1
    assert leases.holders == {}
    assert bus.get_principal(SESSION) is None


@pytest.mark.unit
def test_reaper_never_releases_a_claim_another_session_now_holds(bus: AgentBusStore, leases: FakeLeases) -> None:
    leases.holders[(REPO, 12)] = ("codex", "codex-node-b-20261112-other")
    _dead_session_with_claims(bus, 12)

    result = _reap()

    assert leases.release_calls == []
    assert result["released_claims"] == 0
    assert leases.holders == {(REPO, 12): ("codex", "codex-node-b-20261112-other")}
    assert bus.get_principal(SESSION) is None


@pytest.mark.unit
def test_reaper_dead_letters_a_claim_after_max_failed_releases(
    bus: AgentBusStore, db_path: Path, leases: FakeLeases, caplog: pytest.LogCaptureFixture
) -> None:
    leases.available = False  # RM cannot answer: every attempt fails
    _dead_session_with_claims(bus, 13)
    caplog.set_level(logging.WARNING, logger="dashboard.agent_bus")

    for _ in range(store_ops.MAX_CLAIM_RELEASE_ATTEMPTS - 1):
        _reap()
        assert snapshot()["errors"] == 1
    assert bus.get_principal(SESSION) is not None, "retained while retries remain"
    assert "dead-letter" not in caplog.text

    # The failure count is durable: a restarted hub (fresh store) does not start over.
    restarted = AgentBusStore(db_path)
    assert restarted.release_tracked_claims(SESSION, ROLE, reason="agent_bus lease expired") == 0

    dead = [rec for rec in caplog.records if "dead-letter" in rec.getMessage()]
    assert len(dead) == 1 and dead[0].levelno == logging.ERROR
    assert f"{REPO}#13" in dead[0].getMessage() and SESSION in dead[0].getMessage()

    _reap()  # nothing left to retry: the stale session is finally cleared
    assert bus.get_principal(SESSION) is None
    assert leases.release_calls == []


@pytest.mark.unit
def test_reaper_keeps_partial_progress_when_one_release_fails(
    bus: AgentBusStore, leases: FakeLeases, monkeypatch: pytest.MonkeyPatch
) -> None:
    leases.holders[(REPO, 14)] = (LEASE_AGENT, SESSION)
    leases.holders[(REPO, 15)] = (LEASE_AGENT, SESSION)
    _dead_session_with_claims(bus, 14, 15)
    real_release = leases.release

    def flaky_release(repo: str, issue: int, **kwargs: Any) -> dict[str, Any]:
        if issue == 15:
            leases.release_calls.append({"repo": repo, "issue": issue, **kwargs})
            raise RMScriptError("release_agent_lease failed: HTTP 502")
        return real_release(repo, issue, **kwargs)

    monkeypatch.setattr(claims_mod, "release", flaky_release)
    first = _reap()
    second = _reap()

    assert first["released_claims"] == 1 and second["released_claims"] == 0
    assert [call["issue"] for call in leases.release_calls] == [14, 15, 15], "the released claim is not retried"
    assert bus.get_principal(SESSION) is not None


@pytest.mark.unit
@pytest.mark.parametrize(("session_id", "reason"), [("", "expired"), (SESSION, " ")])
def test_release_tracked_claims_rejects_blank_inputs(bus: AgentBusStore, session_id: str, reason: str) -> None:
    with pytest.raises(ValueError):
        bus.release_tracked_claims(session_id, ROLE, reason=reason)


@pytest.mark.unit
def test_existing_bus_database_gains_the_failure_counter(db_path: Path) -> None:
    import sqlite3

    legacy = sqlite3.connect(str(db_path))
    legacy.execute(
        "CREATE TABLE agent_bus_claims (session_id TEXT NOT NULL, repo TEXT NOT NULL, issue INTEGER NOT NULL, "
        "role TEXT NOT NULL, claimed_at TEXT NOT NULL, PRIMARY KEY (session_id, repo, issue))"
    )
    legacy.execute("INSERT INTO agent_bus_claims VALUES (?, ?, 16, ?, '2026-11-12T00:00:00Z')", (SESSION, REPO, ROLE))
    legacy.commit()
    legacy.close()

    upgraded = AgentBusStore(db_path)
    AgentBusStore(db_path)  # idempotent on a second boot

    row = upgraded._conn().execute("SELECT release_failures FROM agent_bus_claims WHERE issue = 16").fetchone()
    assert row["release_failures"] == 0


def _tracked(bus: AgentBusStore) -> dict[int, int]:
    with closing(bus._conn()) as conn:
        rows = conn.execute("SELECT issue, release_failures FROM agent_bus_claims WHERE session_id = ?", (SESSION,))
        return dict(rows)


@pytest.mark.unit
@pytest.mark.parametrize("during", ["readiness", "lookup", "classification", "revision"])
def test_renewal_before_release_preserves_claims(
    bus: AgentBusStore, db_path: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    peer = AgentBusStore(db_path)
    _dead_session_with_claims(bus, 21)
    leases = FakeLeases()
    leases.holders[(REPO, 21)] = (LEASE_AGENT, SESSION)
    sweep = Mock(return_value={"released": 0})

    def renew(stage: str) -> None:
        if during == stage:
            peer.heartbeat(SESSION, 600)

    def ready(node: str) -> bool:
        renew("readiness")
        return True

    def lookup(repo: str, issue: int) -> dict[str, Any]:
        renew("lookup")
        return leases.check(repo, issue)

    monkeypatch.setattr(reaper.coordination_jobs, "sweep_expired_job_claims", sweep)
    monkeypatch.setattr(claims_mod, "check", lookup)

    def classify(*args: Any, **kwargs: Any) -> str:
        renew("classification")
        return "expired"

    def mirror(*args: str) -> ScriptResult:
        leases.release_calls.append({"module": args[0]})
        return ScriptResult(0, '{"ok":true}', "")

    store = claim_state.ClaimStateStore(db_path.with_name("claims.db"))

    if during == "revision":
        read = store.read_with_revision

        def read_during_heartbeat(*args: Any, **kwargs: Any) -> tuple[claim_state.ClaimRow | None, int]:
            peer.heartbeat(SESSION, 600)
            return read(*args, **kwargs)

        def dispatch(repo: str, issue: int, **kwargs: Any) -> dict[str, Any]:
            # Renew while the last pre-dispatch guard waits for the claim store.
            monkeypatch.setattr(store, "read_with_revision", read_during_heartbeat)
            kwargs["before_release"]()
            return leases.release(repo, issue, **kwargs)

        monkeypatch.setattr(claims_mod, "release", dispatch)

    monkeypatch.setattr(claim_state, "get_store", lambda: store)
    monkeypatch.setattr(claims_mod, "classify_release_reason", classify)
    monkeypatch.setattr(claims_mod, "record_job_claim_activity", lambda **kw: None)
    monkeypatch.setattr(claims_mod, "run_module", mirror)
    with closing(store):
        result = reaper.reap_once(allows_reap=ready)
    assert leases.release_calls == []
    assert result["released_claims"] == 0
    sweep.assert_called_once_with()
    assert bus.require_live(SESSION).role == ROLE
    assert _tracked(bus) == {21: 0}
    assert snapshot()["errors"] == 0


@pytest.mark.unit
@pytest.mark.parametrize("failure", [False, True])
def test_renewal_during_release_stops_sweep_and_preserves_tracking(
    bus: AgentBusStore, db_path: Path, leases: FakeLeases, monkeypatch: pytest.MonkeyPatch, failure: bool
) -> None:
    peer = AgentBusStore(db_path)
    _dead_session_with_claims(bus, 22, 23)
    leases.holders = {(REPO, i): (LEASE_AGENT, SESSION) for i in (22, 23)}

    def in_flight(repo: str, issue: int, **kwargs: Any) -> dict[str, Any]:
        leases.release_calls.append({"issue": issue})
        peer.heartbeat(SESSION, 600)
        peer.track_claim(SESSION, ROLE, REPO, issue)
        if failure:
            raise RMScriptError("timeout")
        return {"released": True}

    monkeypatch.setattr(claims_mod, "release", in_flight)
    result = _reap()
    assert len(leases.release_calls) == 1
    assert result["released_claims"] == int(not failure)
    assert bus.require_live(SESSION).role == ROLE
    assert _tracked(bus) == {22: 0, 23: 0}
    assert snapshot()["errors"] == 0


@pytest.mark.unit
def test_renewal_before_final_delete_keeps_new_tracking(
    bus: AgentBusStore, db_path: Path, leases: FakeLeases, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dead_session_with_claims(bus)
    peer = AgentBusStore(db_path)
    drop = bus.drop_principal

    def renew_then_drop(*args: Any, **kwargs: Any) -> None:
        peer.heartbeat(SESSION, 600)
        peer.track_claim(SESSION, ROLE, REPO, 24)
        drop(*args, **kwargs)

    monkeypatch.setattr(bus, "drop_principal", renew_then_drop)
    _reap()
    assert bus.require_live(SESSION).role == ROLE
    assert _tracked(bus) == {24: 0}


@pytest.mark.unit
def test_heartbeat_cannot_report_success_if_reaper_won(
    bus: AgentBusStore, db_path: Path, leases: FakeLeases, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bus import store as bus_store

    peer = AgentBusStore(db_path)
    _dead_session_with_claims(bus)
    deadline = bus_store.iso_after

    def reap_before_update(seconds: int) -> str:
        _reap()
        assert bus.get_principal(SESSION) is None
        return deadline(seconds)

    monkeypatch.setattr(bus_store, "iso_after", reap_before_update)
    with pytest.raises(KeyError, match=SESSION):
        peer.heartbeat(SESSION, 600)


@pytest.mark.unit
@pytest.mark.parametrize("change", ["mint", "renew", "reacquire", "heartbeat", "unchanged"])
def test_reaper_cannot_close_a_claim_changed_during_the_mirror_write(
    bus: AgentBusStore, db_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A second hub may acquire or renew under the same identity while RM is busy."""
    # Even the exact same renewal deadline can be emitted on a coarse clock.
    monkeypatch.setattr(claim_state, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    _dead_session_with_claims(bus, 25)
    peer = AgentBusStore(db_path)
    path = db_path.with_name("claims.db")
    leases = FakeLeases()
    leases.holders[(REPO, 25)] = (LEASE_AGENT, SESSION)
    activity: list[dict[str, Any]] = []
    monkeypatch.setattr(reaper.coordination_jobs, "sweep_expired_job_claims", lambda: {"released": 0})
    monkeypatch.setattr(claims_mod, "check", leases.check)
    monkeypatch.setattr(claims_mod, "classify_release_reason", lambda *a, **kw: "expired")
    monkeypatch.setattr(claims_mod, "record_job_claim_activity", lambda **kw: activity.append(kw))
    with closing(claim_state.ClaimStateStore(path)) as store, closing(claim_state.ClaimStateStore(path)) as other:
        monkeypatch.setattr(claim_state, "get_store", lambda: store)
        if change != "mint":
            assert store.try_acquire(REPO, 25, agent=LEASE_AGENT, session=SESSION, reserve_ttl_s=600).acquired

        def mirror(*args: str) -> ScriptResult:
            leases.release_calls.append({"module": args[0]})
            if change != "unchanged":
                peer.heartbeat(SESSION, 600)
            if change in ("heartbeat", "unchanged"):
                return ScriptResult(0, '{"ok":true}', "")
            if change == "reacquire":
                assert other.release(REPO, 25, agent=LEASE_AGENT, session=SESSION, token=1)
            acquired = other.try_acquire(REPO, 25, agent=LEASE_AGENT, session=SESSION, reserve_ttl_s=600)
            assert acquired.acquired and acquired.renewed == (change == "renew")
            peer.track_claim(SESSION, ROLE, REPO, 25)
            return ScriptResult(0, '{"ok":true}', "")

        monkeypatch.setattr(claims_mod, "run_module", mirror)
        result = _reap()
        assert leases.release_calls == [{"module": "release_agent_lease"}]
        row = store.read(REPO, 25)
        if change == "unchanged":
            assert row is None and result["released_claims"] == 1 and len(activity) == 1
            assert bus.get_principal(SESSION) is None and not _tracked(bus)
            return
        assert row is not None and row.token == (2 if change == "reacquire" else 1)
        decision = store.claim_log(REPO, 25)[-1]
        if change != "heartbeat":
            assert (decision["event"], decision["outcome"]) == ("force_released", "rejected")
        assert store.verify_claim_lineage(REPO, 25).consistent
    assert result["released_claims"] == 0 and not activity
    assert bus.require_live(SESSION).role == ROLE
    assert _tracked(bus) == {25: 0}
    assert snapshot()["errors"] == 0


@pytest.mark.unit
@pytest.mark.parametrize("during", ["lookup", "classification", "mirror", "timeout", "lookup_error", "mirror_error"])
def test_reaper_defers_when_issue_renews_before_bus_heartbeat(
    bus: AgentBusStore, db_path: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    """A second hub can renew the issue before its next agent-bus heartbeat."""
    _dead_session_with_claims(bus, 26)
    path = db_path.with_name("claims.db")
    leases = FakeLeases()
    leases.holders[(REPO, 26)] = (LEASE_AGENT, SESSION)
    monkeypatch.setattr(reaper.coordination_jobs, "sweep_expired_job_claims", lambda: {"released": 0})
    monkeypatch.setattr(claims_mod, "record_job_claim_activity", lambda **kw: None)
    with closing(claim_state.ClaimStateStore(path)) as store, closing(claim_state.ClaimStateStore(path)) as peer:
        monkeypatch.setattr(claim_state, "get_store", lambda: store)
        assert store.try_acquire(REPO, 26, agent=LEASE_AGENT, session=SESSION).acquired

        def lookup(repo: str, issue: int) -> dict[str, Any]:
            if leases.available and during in ("lookup", "lookup_error"):
                assert peer.try_acquire(repo, issue, agent=LEASE_AGENT, session=SESSION).renewed
                if during == "lookup_error":
                    raise OSError("holder lookup interrupted")
            return leases.check(repo, issue)

        def classify(*args: Any, **kwargs: Any) -> str:
            if during == "classification":
                assert peer.try_acquire(REPO, 26, agent=LEASE_AGENT, session=SESSION).renewed
            return "expired"

        def mirror(*args: str) -> ScriptResult:
            leases.release_calls.append({"module": args[0]})
            if during in ("mirror", "timeout", "mirror_error"):
                assert peer.try_acquire(REPO, 26, agent=LEASE_AGENT, session=SESSION).renewed
                if during == "mirror_error":
                    raise OSError("mirror read interrupted")
                if during == "timeout":
                    return ScriptResult(130, "", "timed out")
            return ScriptResult(0, '{"ok":true}', "")

        monkeypatch.setattr(claims_mod, "check", lookup)
        monkeypatch.setattr(claims_mod, "classify_release_reason", classify)
        monkeypatch.setattr(claims_mod, "run_module", mirror)
        # A stale failure on the last retry would delete both the tracking and registration.
        prior = store_ops.MAX_CLAIM_RELEASE_ATTEMPTS - 1
        leases.available = False
        for _ in range(prior):
            _reap()
        assert _tracked(bus) == {26: prior}
        leases.available = True
        assert _reap()["released_claims"] == 0
        assert len(leases.release_calls) == int(during in ("mirror", "timeout", "mirror_error"))
        accepted = [d["event"] for d in store.claim_log(REPO, 26) if d["outcome"] == "accepted"]
        assert accepted == ["minted", "renewed"]
        assert store.read(REPO, 26) is not None
    assert _tracked(bus) == {26: prior}
    assert bus.get_principal(SESSION) is not None
    assert snapshot()["errors"] == 0
