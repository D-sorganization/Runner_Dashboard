"""ISA-18.2 abnormal-condition alarms for the UpstreamDrift pilot (#4857, th_9b7c1f410c8d)."""

from __future__ import annotations

import random
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from staff.barb_outbox import LATCH_KIND, OutboxConflictError, OutboxStore
from staff.conversations import ConversationStore
from staff.isa18_abnormal_alarms import (
    HEARTBEAT_STALE_S,
    MAX_WAKES_PER_DAY,
    SWEEP_INTERVAL_S,
    AgentBusWakePublisher,
    Isa18AlarmController,
    PullFacts,
    SweepFacts,
    facts_from_nodes,
    in_pilot,
    pilot_repos,
)

_REPO = "D-sorganization/Runner_Dashboard"


def _now(hours: int = 0) -> datetime:
    return datetime(2026, 12, 1, 12, 0, tzinfo=UTC) + timedelta(hours=hours)


def _outbox(tmp_path: Path) -> OutboxStore:
    store = ConversationStore(tmp_path / "node.sqlite3")
    return store.barb_outbox(max_entries=50, max_bytes=1_000_000, max_entry_bytes=10_000, rng=random.Random(1))


def _facts(
    *,
    repo: str = _REPO,
    queue_depth: int = 0,
    pulls: tuple[PullFacts, ...] = (),
    quota: float | None = 0.1,
    heartbeat: float | None = 0.0,
    hours: int = 0,
) -> SweepFacts:
    return SweepFacts(
        repo=repo,
        queue_depth=queue_depth,
        pulls=pulls,
        quota_fraction=quota,
        heartbeat_age_s=heartbeat,
        now=_now(hours),
    )


def _starve(repo: str = _REPO, **kw: Any) -> SweepFacts:
    pulls = kw.pop("pulls", (PullFacts(number=11, eligible_unheld=True),))
    return _facts(repo=repo, pulls=pulls, **kw)


class _Latch:
    def __init__(self, inner: OutboxStore) -> None:
        self.inner = inner
        self.events: list[str] = []

    def acquire_incident_latch(self, **kwargs: Any) -> tuple[str, bool]:
        self.events.append("latch")
        return self.inner.acquire_incident_latch(**kwargs)

    def incident_latch_payload(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.inner.incident_latch_payload(**kwargs)

    def depth(self) -> int:
        return self.inner.depth()


def _controller(
    tmp_path: Path,
    *,
    can_run: Any = None,
    publish: Any = None,
    notify: Any = None,
) -> tuple[Isa18AlarmController, _Latch, list[Any], list[Any]]:
    latch = _Latch(_outbox(tmp_path))
    wakes: list[Any] = []
    notes: list[Any] = []

    def _can() -> tuple[bool, str]:
        latch.events.append("budget")
        return (True, "ok") if can_run is None else can_run()

    def _pub(env: Any) -> None:
        latch.events.append("publish")
        wakes.append(env)
        if publish is not None:
            publish(env)

    def _note(topic: str, title: str, body: str) -> None:
        notes.append((topic, title, body))
        if notify is not None:
            notify(topic, title, body)

    ctrl = Isa18AlarmController(
        latch, state_path=tmp_path / "isa18.sqlite3", can_run=_can, publish_wake=_pub, notify_operator=_note
    )
    return ctrl, latch, wakes, notes


@pytest.mark.unit
def test_constants_match_the_pilot_contract() -> None:
    assert SWEEP_INTERVAL_S == 20 * 60
    assert HEARTBEAT_STALE_S == 45 * 60
    assert MAX_WAKES_PER_DAY == 3


@pytest.mark.unit
def test_module_cannot_merge_requeue_or_release_holds() -> None:
    text = (Path(__file__).resolve().parents[2] / "backend" / "staff" / "isa18_abnormal_alarms.py").read_text(
        encoding="utf-8"
    )
    for banned in ("automerge_guard", "gh pr merge", "run_merge_shepherd_pass", "requeue_suppression"):
        assert banned not in text


@pytest.mark.unit
def test_latch_is_immutable_delivered_and_depth_neutral(tmp_path: Path) -> None:
    box = _outbox(tmp_path)
    before = box.depth()
    oid, created = box.acquire_incident_latch(
        incident_id="isa18-queue_starvation-Runner_Dashboard-1", repo="Runner_Dashboard", alarm_tier="tier1"
    )
    again, created_again = box.acquire_incident_latch(
        incident_id="isa18-queue_starvation-Runner_Dashboard-1", repo="Runner_Dashboard", alarm_tier="tier1"
    )
    assert created and not created_again and oid == again
    assert box.depth() == before
    payload = box.incident_latch_payload(
        incident_id="isa18-queue_starvation-Runner_Dashboard-1", repo="Runner_Dashboard"
    )
    assert payload == {
        "incident_id": "isa18-queue_starvation-Runner_Dashboard-1",
        "repo": "Runner_Dashboard",
        "alarm_tier": "tier1",
    }
    with pytest.raises(OutboxConflictError):
        box.enqueue(
            "isa18_incident",
            "Runner_Dashboard",
            "isa18-queue_starvation-Runner_Dashboard-1",
            1,
            {
                "incident_id": "isa18-queue_starvation-Runner_Dashboard-1",
                "repo": "Runner_Dashboard",
                "alarm_tier": "tier1",
                "skip": "later",
            },
            terminal=True,
        )


@pytest.mark.unit
def test_starvation_wakes_once_latch_before_budget_and_coalesces(tmp_path: Path) -> None:
    ctrl, latch, wakes, _notes = _controller(tmp_path)
    assert ctrl.evaluate(_starve()).wakes == ()
    assert "budget" not in latch.events
    result = ctrl.evaluate(_starve())
    env = result.wakes[0]
    assert [e for e in latch.events if e in {"latch", "budget", "publish"}] == ["latch", "budget", "publish"]
    assert env.to == "rd-barb" and "#" not in env.to and env.alarm_tier == "tier1"
    assert "read-only" in env.body.lower() and "do not merge" in env.body.lower()
    assert env.work_number == 11
    for _ in range(4):
        assert ctrl.evaluate(_starve()).wakes == ()
    assert latch.events.count("budget") == 1 and latch.events.count("publish") == 1 and len(wakes) == 1
    payload = latch.incident_latch_payload(incident_id=env.incident_id, repo="Runner_Dashboard")
    assert payload == {"incident_id": env.incident_id, "repo": "Runner_Dashboard", "alarm_tier": "tier1"}
    assert any(kind == "queue_starvation" and reason == "coalesced" for kind, reason in ctrl.evaluate(_starve()).skips)


@pytest.mark.unit
def test_denied_budget_defers_the_same_incident_and_publishes_after_recovery(tmp_path: Path) -> None:
    """A refused budget must not swallow the wake (#4857 review): retry, then publish once."""
    allowed = {"ok": False}

    def can_run() -> tuple[bool, str]:
        return allowed["ok"], "ok" if allowed["ok"] else "budget unavailable"

    ctrl, latch, wakes, _notes = _controller(tmp_path, can_run=can_run)
    assert ctrl.evaluate(_starve()).wakes == ()  # sweep 1: pending confirmation
    deferred = ctrl.evaluate(_starve())  # sweep 2: latch created, budget refuses
    assert deferred.wakes == ()
    assert any(kind == "queue_starvation" and skip.startswith("budget:") for kind, skip in deferred.skips)
    assert latch.events.count("latch") == 1 and latch.events.count("budget") == 1 and wakes == []
    incident = str(ctrl._get(_REPO, "queue_starvation")["incident"])
    assert incident

    ctrl.evaluate(_starve())  # sweep 3: the same incident retries, not coalesced
    assert latch.events.count("budget") == 2 and latch.events.count("latch") == 1 and wakes == []

    allowed["ok"] = True
    result = ctrl.evaluate(_starve())  # budget returns: the deferred wake goes out
    assert len(result.wakes) == 1 and len(wakes) == 1
    assert wakes[0].incident_id == incident
    assert wakes[0].to == "rd-barb" and wakes[0].alarm_tier == "tier1"
    assert ctrl._wakes_on("2026-12-01") == 1  # refusals never burned the daily budget
    assert ctrl.evaluate(_starve()).wakes == ()  # published incidents coalesce again
    assert latch.events.count("publish") == 1


@pytest.mark.unit
def test_budget_deferred_incident_survives_a_quota_inhibit_and_publishes_after_release(tmp_path: Path) -> None:
    """budget -> inhibit -> release must still publish the latched wake (#4859 exact-head review, finding 1)."""
    allowed = {"ok": False}

    def can_run() -> tuple[bool, str]:
        return allowed["ok"], "ok" if allowed["ok"] else "exhausted"

    ctrl, latch, wakes, _notes = _controller(tmp_path, can_run=can_run)
    ctrl.evaluate(_starve())  # pending confirmation
    ctrl.evaluate(_starve())  # latched, budget refuses
    incident = str(ctrl._get(_REPO, "queue_starvation")["incident"])
    inhibited = ctrl.evaluate(_starve(quota=0.85))  # quota inhibit overwrites the skip note
    assert ("queue_starvation", "quota inhibit") in inhibited.skips and wakes == []

    allowed["ok"] = True
    released = ctrl.evaluate(_starve(quota=0.10))  # inhibit released, budget OK
    assert len(released.wakes) == 1 and released.wakes[0].incident_id == incident  # same tier-1 latch
    assert latch.events.count("publish") == 1
    assert ctrl._wakes_on("2026-12-01") == 1
    assert ctrl.evaluate(_starve(quota=0.10)).wakes == ()  # delivered: coalesces from now on


@pytest.mark.unit
def test_budget_deferred_incident_survives_the_daily_cap_and_publishes_next_day(tmp_path: Path) -> None:
    """A deferred incident blocked by the daily cap retries once the LA day rolls over."""
    ctrl, _latch, wakes, _notes = _controller(tmp_path, can_run=lambda: (False, "exhausted"))
    ctrl.evaluate(_starve())
    ctrl.evaluate(_starve())  # latched, budget refuses
    incident = str(ctrl._get(_REPO, "queue_starvation")["incident"])
    ctrl._meta_set("wakes:2026-12-01", str(MAX_WAKES_PER_DAY))  # other incidents spent the day's cap
    capped = ctrl.evaluate(_starve())
    assert ("queue_starvation", "daily cap") in capped.skips and wakes == []

    ctrl._can_run = lambda: (True, "ok")
    next_day = ctrl.evaluate(_starve(hours=24))
    assert len(next_day.wakes) == 1 and next_day.wakes[0].incident_id == incident


@pytest.mark.unit
def test_publish_failure_keeps_the_cap_slot_and_retries_the_same_incident(tmp_path: Path) -> None:
    """A raising publish must not burn a daily-cap slot or drop the incident (#4859 review, finding 2)."""
    failures = {"left": 1}

    def publish(_env: Any) -> None:
        if failures["left"]:
            failures["left"] -= 1
            raise sqlite3.OperationalError("database is locked")

    ctrl, latch, wakes, _notes = _controller(tmp_path, publish=publish)
    ctrl.evaluate(_starve())
    failed = ctrl.evaluate(_starve())  # publish raises: contained, nothing spent
    assert failed.wakes == ()
    assert any(kind == "queue_starvation" and skip.startswith("publish:") for kind, skip in failed.skips)
    assert ctrl._wakes_on("2026-12-01") == 0
    incident = str(ctrl._get(_REPO, "queue_starvation")["incident"])

    retried = ctrl.evaluate(_starve())  # same incident retried, not coalesced
    assert len(retried.wakes) == 1 and retried.wakes[0].incident_id == incident
    assert latch.events.count("latch") == 1 and latch.events.count("publish") == 2
    assert ctrl._wakes_on("2026-12-01") == 1
    assert ctrl.evaluate(_starve()).wakes == ()
    assert len(wakes) == 2  # the recorder saw both attempts; only the second was delivered


@pytest.mark.unit
def test_default_controller_targets_live_hub_seams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``default_controller`` must use the live bus, the live conversation store and ``push.notify``."""
    import os

    import push

    from staff import isa18_abnormal_alarms as mod

    monkeypatch.setattr(mod, "_CONTROLLERS", {})

    sent: list[Any] = []

    class _FakeBus:
        def send(self, body: Any) -> None:
            sent.append(body)

        def get_principal(self, _session: str) -> None:
            return None

        def register(self, **_kw: Any) -> None:
            return None

    monkeypatch.setattr("agent_bus.store.get_store", lambda: _FakeBus())

    latched: list[dict[str, Any]] = []

    class _FakeOutbox:
        def acquire_incident_latch(self, **kwargs: Any) -> tuple[str, bool]:
            latched.append(kwargs)
            return f"o{len(latched)}", True

    class _FakeConversations:
        def barb_outbox(self) -> Any:
            return _FakeOutbox()

    monkeypatch.setattr("staff.conversations.get_conversation_store", lambda: _FakeConversations())

    notes: list[tuple[str, str, str]] = []
    monkeypatch.setattr(push, "notify", lambda topic, title, body: notes.append((topic, title, body)))

    ctrl = mod.default_controller()
    ctrl._publish(wakes_env())
    assert len(sent) == 1 and sent[0].alarm_tier == "tier1" and sent[0].to == "rd-barb"
    ctrl._notify("staff.escalation", "ISA-18.2 missing heartbeat", "detail")
    assert notes == [("staff.escalation", "ISA-18.2 missing heartbeat", "detail")]
    ctrl._latch.acquire_incident_latch(incident_id="i-1", repo="r", alarm_tier="tier1")
    assert latched == [{"incident_id": "i-1", "repo": "r", "alarm_tier": "tier1"}]
    assert not (Path(os.environ["ISA18_STATE_DIR"]) / "agent_bus.sqlite3").exists()


@pytest.mark.unit
def test_daily_cap_blocks_the_fourth_incident_until_the_next_day(tmp_path: Path) -> None:
    ctrl, latch, wakes, _notes = _controller(tmp_path)
    for i, repo in enumerate(("A", "B", "C", "D")):
        ctrl.evaluate(_starve(repo, hours=0))
        ctrl.evaluate(_starve(repo, hours=0))
        assert len(wakes) == min(i + 1, 3)
    assert latch.events.count("budget") == 3
    ctrl.evaluate(_starve("D"))
    assert latch.events.count("budget") == 3 and len(wakes) == 3
    ctrl.evaluate(_starve("D", hours=24))
    assert len(wakes) == 4


@pytest.mark.unit
def test_rearm_requires_two_healthy_sweeps(tmp_path: Path) -> None:
    ctrl, _latch, wakes, _notes = _controller(tmp_path)
    ctrl.evaluate(_starve())
    ctrl.evaluate(_starve())
    ctrl.evaluate(_facts())
    ctrl.evaluate(_starve())
    assert len(wakes) == 1
    ctrl.evaluate(_facts())
    ctrl.evaluate(_facts())
    ctrl.evaluate(_starve())
    ctrl.evaluate(_starve())
    assert len(wakes) == 2 and wakes[0].incident_id != wakes[1].incident_id


@pytest.mark.unit
def test_quota_hysteresis_inhibits_tier1_until_below_60(tmp_path: Path) -> None:
    ctrl, latch, wakes, notes = _controller(tmp_path)
    ctrl.evaluate(_starve(quota=0.8))
    ctrl.evaluate(_starve(quota=0.7))
    assert wakes == [] and latch.events.count("budget") == 0
    assert any(topic == "staff.escalation" and "quota" in title.lower() for topic, title, _body in notes)
    assert len(notes) == 1
    ctrl.evaluate(_starve(quota=0.59))
    assert len(wakes) == 1 and latch.events.count("budget") == 1
    assert latch.events[0] == "latch"


@pytest.mark.unit
def test_stale_heartbeat_suppresses_queue_health_until_telemetry_is_fresh(tmp_path: Path) -> None:
    ctrl, latch, wakes, notes = _controller(tmp_path)
    stale = _starve(
        heartbeat=HEARTBEAT_STALE_S + 1, pulls=(PullFacts(number=4, eligible_unheld=True, manual_hold=True),)
    )
    ctrl.evaluate(stale)
    ctrl.evaluate(stale)
    assert wakes == [] and latch.events.count("budget") == 0
    assert any("heartbeat" in title.lower() for _t, title, _b in notes)
    assert not any("manual hold" in title.lower() or "queue" in title.lower() for _t, title, _b in notes)
    ctrl.evaluate(_starve())
    assert wakes == []
    ctrl.evaluate(_starve())
    assert len(wakes) == 1


@pytest.mark.unit
def test_tier2_operator_alarms_do_not_publish_to_the_bus(tmp_path: Path) -> None:
    ctrl, latch, wakes, notes = _controller(tmp_path)
    pulls = (
        PullFacts(number=7, manual_hold=True),
        PullFacts(number=8, manual_dequeue=True),
        PullFacts(number=9, bounce_limit=True),
    )
    first = ctrl.evaluate(_facts(pulls=pulls))
    second = ctrl.evaluate(_facts(pulls=pulls))
    assert wakes == [] and "publish" not in latch.events and "budget" not in latch.events
    assert {alarm.kind for alarm in first.operator} == {"manual_hold", "manual_dequeue", "bounce_limit"}
    assert all(alarm.alarm_tier == "tier2" for alarm in first.operator)
    assert len(notes) == 3 and len(second.operator) == 3 and len(notes) == 3
    cleared = ctrl.evaluate(_facts())
    assert cleared.operator == ()


@pytest.mark.unit
def test_node_classifier_matches_starvation_and_sole_stale_review() -> None:
    clean = {
        "number": 11,
        "state": "OPEN",
        "isDraft": False,
        "title": "ready",
        "mergeable": "MERGEABLE",
        "headRefOid": "head",
        "labels": {"nodes": []},
        "mergeQueueEntry": None,
        "reviewDecision": "APPROVED",
        "reviews": {"nodes": [{"state": "APPROVED", "commit": {"oid": "head"}}]},
        "commits": {
            "nodes": [{"commit": {"committedDate": "2026-12-01T00:00:00Z", "statusCheckRollup": {"state": "SUCCESS"}}}]
        },
        "timelineItems": {"nodes": []},
    }
    stale = {
        **clean,
        "number": 12,
        "headRefOid": "new",
        "reviewDecision": "CHANGES_REQUESTED",
        "reviews": {"nodes": [{"state": "CHANGES_REQUESTED", "commit": {"oid": "old"}}]},
    }
    blocked = {
        **stale,
        "number": 13,
        "commits": {
            "nodes": [{"commit": {"committedDate": "2026-12-01T00:00:00Z", "statusCheckRollup": {"state": "FAILURE"}}}]
        },
    }
    held = {**clean, "number": 14, "title": "held", "labels": {"nodes": [{"name": "hold"}]}}
    dequeued = {
        **clean,
        "number": 15,
        "timelineItems": {"nodes": [{"createdAt": "2026-12-01T01:00:00Z", "reason": "MANUAL"}]},
    }
    bounced = {
        **clean,
        "number": 16,
        "timelineItems": {
            "nodes": [
                {"createdAt": "2026-12-01T01:00:00Z", "reason": "FAILED_CHECKS"},
                {"createdAt": "2026-12-01T02:00:00Z", "reason": "FAILED_CHECKS"},
            ]
        },
    }
    empty = facts_from_nodes(
        _REPO, 0, [clean, stale, blocked, held, dequeued, bounced], quota_fraction=0.1, heartbeat_age_s=0.0, now=_now()
    )
    by_number = {pull.number: pull for pull in empty.pulls}
    assert by_number[11].eligible_unheld and not by_number[12].eligible_unheld
    assert by_number[12].stale_changes_requested_sole and not by_number[13].stale_changes_requested_sole
    assert by_number[14].manual_hold and by_number[15].manual_dequeue and by_number[16].bounce_limit
    queued = facts_from_nodes(_REPO, 2, [clean], quota_fraction=None, heartbeat_age_s=None, now=_now())
    assert queued.queue_depth == 2 and queued.pulls[0].eligible_unheld


@pytest.mark.unit
def test_publisher_addresses_rd_barb_once_and_timeout_does_not_repost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bus.inbox_webhook import _post_once
    from agent_bus.store import AgentBusStore
    from identity import Principal

    calls = {"n": 0}

    def boom(*_a: Any, **_k: Any) -> None:
        calls["n"] += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr("agent_bus.inbox_webhook.urlopen", boom)
    _post_once("https://example.test/hook", b"{}")
    assert calls["n"] == 1

    seen: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "agent_bus.inbox_webhook.schedule_inbox_webhooks",
        lambda address, message, *, store: seen.append((address, message)),
    )
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "runs.sqlite3"))
    from staff.conversations import reset_conversation_store

    from staff import store as staff_store_mod

    staff_store_mod.reset_store()
    reset_conversation_store()
    bus = AgentBusStore(tmp_path / "bus.sqlite3")
    bus.register(
        session_id="isa18-sweep",
        role="isa18-sweep",
        provider="runner-dashboard",
        node="hub",
        principal=Principal(id="agent-isa18-sweep", type="bot", name="isa18", roles=["bot"]),
        lease_seconds=600,
        mint_token=False,
    )
    publisher = AgentBusWakePublisher(bus)
    env = wakes_env()
    publisher.publish(env)
    publisher.publish(env)
    assert len(seen) == 1
    assert seen[0][0] == "rd-barb"
    assert seen[0][1]["to"] == "rd-barb" and seen[0][1]["alarm_tier"] == "tier1" and "#" not in seen[0][1]["to"]


def wakes_env() -> Any:
    from staff.isa18_abnormal_alarms import WakeEnvelope

    return WakeEnvelope(
        incident_id="isa18-queue_starvation-Runner_Dashboard-1",
        repo="Runner_Dashboard",
        alarm_tier="tier1",
        kind="queue_starvation",
        work_number=11,
        body="Read-only diagnosis. Do not merge, requeue, or release holds.",
        to="rd-barb",
    )


@pytest.mark.unit
def test_shepherd_pass_invokes_the_observer() -> None:
    from coordination.merge_shepherd_pass import PassConfig, run_merge_shepherd_pass

    seen: list[tuple[str, int]] = []

    def fetch(_owner: str, _name: str) -> dict[str, Any]:
        return {
            "repository": {
                "mergeQueue": {"entries": {"totalCount": 0}},
                "armedPullRequests": {"totalCount": 0, "nodes": []},
                "pullRequests": {"nodes": []},
            }
        }

    summary = run_merge_shepherd_pass(
        config=PassConfig(live=False, isa18_observer=lambda repo, depth, _nodes: seen.append((repo, depth))),
        fetch_graphql=fetch,
    )
    assert summary.repos and seen and all(depth == 0 for _repo, depth in seen)


@pytest.mark.unit
def test_pilot_allow_list_defaults_to_upstreamdrift(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ISA18_PILOT_REPOS", raising=False)
    assert pilot_repos() == frozenset({"UpstreamDrift"})
    assert in_pilot("D-sorganization/UpstreamDrift") and in_pilot("UpstreamDrift")
    assert not in_pilot("D-sorganization/Runner_Dashboard")
    monkeypatch.setenv("ISA18_PILOT_REPOS", " UpstreamDrift , D-sorganization/Repository_Management ")
    assert in_pilot("D-sorganization/Repository_Management") and not in_pilot("D-sorganization/Tools")


@pytest.mark.unit
def test_observe_records_nothing_outside_the_pilot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pilot is one repo for one week: a non-pilot sweep must not latch, wake or notify."""
    monkeypatch.delenv("ISA18_PILOT_REPOS", raising=False)
    ctrl, latch, wakes, notes = _controller(tmp_path)
    result = ctrl.observe_facts("D-sorganization/Runner_Dashboard", 0, (), now=_now(), quota_fraction=0.9)
    assert result.wakes == () and result.operator == ()
    assert wakes == [] and notes == [] and latch.events == []
    assert result.skips == (("D-sorganization/Runner_Dashboard", "outside pilot"),)


@pytest.mark.unit
def test_observe_still_alarms_for_the_pilot_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ISA18_PILOT_REPOS", raising=False)
    ctrl, _latch, _wakes, notes = _controller(tmp_path)
    result = ctrl.observe_facts("D-sorganization/UpstreamDrift", 0, (), now=_now(), quota_fraction=0.9)
    assert [alarm.kind for alarm in result.operator] == ["quota_pressure"]
    assert any("quota pressure" in title.lower() for _topic, title, _body in notes)


@pytest.mark.unit
@pytest.mark.parametrize("extra_healthy_sweep", [False, True])
def test_two_heartbeat_outages_each_notify_the_operator(tmp_path: Path, extra_healthy_sweep: bool) -> None:
    ctrl, _latch, _wakes, notes = _controller(tmp_path)

    def sweep(hour: int, minute: int) -> None:
        ctrl.observe_heartbeat(now=datetime(2026, 12, 1, hour, minute, tzinfo=UTC))

    sweep(12, 0)
    sweep(13, 0)
    first = [title for _topic, title, _body in notes if "heartbeat" in title.lower()]
    assert len(first) == 1
    if extra_healthy_sweep:
        sweep(13, 20)
        assert len(notes) == 1
    sweep(14, 20)
    second = [title for _topic, title, _body in notes if "heartbeat" in title.lower()]
    assert len(second) == 2


@pytest.mark.unit
def test_two_tier1_conditions_publish_one_wake_and_retry_the_other(tmp_path: Path) -> None:
    """Both confirmed tier-1 conditions in one sweep must not publish twice or crash.

    The second incident stays latched and unpublished so the next sweep can deliver it.
    """
    ctrl, _latch, wakes, _notes = _controller(tmp_path)
    facts = _facts(
        pulls=(
            PullFacts(number=11, eligible_unheld=True),
            PullFacts(number=12, stale_changes_requested_sole=True),
        )
    )
    assert ctrl.evaluate(facts).wakes == ()
    result = ctrl.evaluate(facts)
    assert len(result.wakes) == 1
    assert result.wakes[0].kind == "queue_starvation"
    assert any(kind == "stale_changes_requested" and reason == "one wake per sweep" for kind, reason in result.skips)
    retried = ctrl.evaluate(facts)
    assert len(retried.wakes) == 1
    assert retried.wakes[0].kind == "stale_changes_requested"
    assert [wake.kind for wake in wakes] == ["queue_starvation", "stale_changes_requested"]


@pytest.mark.unit
def test_replayed_earlier_heartbeat_does_not_raise_or_rewind(tmp_path: Path) -> None:
    """A clock-skewed or replayed heartbeat is idempotent: age clamps at 0 and the stamp stays put."""
    ctrl, _latch, _wakes, _notes = _controller(tmp_path)
    later = datetime(2026, 12, 1, 13, 0, tzinfo=UTC)
    earlier = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    ctrl.observe_heartbeat(now=later)
    ctrl.observe_heartbeat(now=earlier)
    assert ctrl._meta_get("heartbeat") == later.isoformat()


@pytest.mark.unit
def test_claim_due_does_not_deliver_a_pending_incident_latch(tmp_path: Path) -> None:
    """A synthetic latch is not a Barb run-card, even while it is still pending."""
    box = _outbox(tmp_path)
    incident = "isa18-queue_starvation-Runner_Dashboard-9"
    box.enqueue(
        LATCH_KIND,
        "Runner_Dashboard",
        incident,
        1,
        {"alarm_tier": "tier1", "incident_id": incident, "repo": "Runner_Dashboard"},
        terminal=True,
    )
    assert box.claim_due(limit=5) == []


@pytest.mark.unit
def test_latch_acquire_survives_a_run_card_enqueued_before_delivery(tmp_path: Path) -> None:
    """Delivering the latch must not raise when another card lands before the depth check."""
    box = _outbox(tmp_path)
    deliver = box.mark_delivered

    def interleave(outbox_id: str, **kwargs: Any) -> None:
        box.enqueue("run_card", "thread-1", "run-1", 1, {"n": 1})
        deliver(outbox_id, **kwargs)

    box.mark_delivered = interleave  # type: ignore[method-assign]
    before = box.depth()
    incident = "isa18-queue_starvation-Runner_Dashboard-2"
    _outbox_id, created = box.acquire_incident_latch(incident_id=incident, repo="Runner_Dashboard", alarm_tier="tier1")
    assert created is True
    assert box.depth() == before
    assert box.pending_for("Runner_Dashboard", incident) == []
    assert box.incident_latch_payload(incident_id=incident, repo="Runner_Dashboard") == {
        "alarm_tier": "tier1",
        "incident_id": incident,
        "repo": "Runner_Dashboard",
    }
