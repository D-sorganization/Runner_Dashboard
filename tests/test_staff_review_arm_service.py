"""Service status, dispatch cap, stall alert (#4249) and #4816 admission priority."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from staff.review_arm.armer import ArmOutcome
from staff.review_arm.ledger import Ledger
from staff.review_arm.policy import AdmissionRuntime, Candidate, LiveHead, bottleneck_prs
from staff.review_arm.processor import VerdictProcessor
from staff.review_arm.service import ReviewArmService
from staff.review_arm.verdicts import RunOutcome

HEAD = "a" * 40


def candidate(pr: int = 42, **kwargs: object) -> Candidate:
    base = Candidate(
        "Runner_Dashboard",
        pr,
        HEAD,
        author_provider="cursor-agent",
        checks_green=True,
        checks_head=HEAD,
        holds_available=True,
    )
    return replace(base, **kwargs)  # type: ignore[arg-type]


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def test_status_reports_host_queue_and_times() -> None:
    port = Mock()
    port.candidates.return_value = [candidate(), candidate(43, approved=True)]
    clock = Clock()
    service = ReviewArmService(port, enabled=True, dry_run=True, host="hub-a", clock=clock)
    service.cycle()
    status = service.status()
    assert status["host"] == "hub-a"
    assert status["dry_run"] is True
    assert status["last_intake"] == clock.now.isoformat()
    assert status["last_dispatch"] == clock.now.isoformat()  # dry-run: would-dispatch
    assert status["last_arm"] == clock.now.isoformat()
    assert status["queue_depth"] == 1  # the review obligation stays open in dry-run
    actions = [d["action"] for d in status["recent_decisions"]]  # type: ignore[union-attr]
    assert actions == ["review", "arm"]


def test_dispatch_cap_defers_extra_reviews() -> None:
    port = Mock()
    port.candidates.return_value = [candidate(n) for n in range(1, 5)]
    port.refresh.side_effect = lambda c: c
    service = ReviewArmService(port, enabled=True, dry_run=False, max_dispatch=2)
    service.cycle()
    assert port.dispatch.call_count == 2
    status = service.status()
    assert status["counts"] == {"review": 2, "dispatch_cap_defer": 2}
    assert status["queue_depth"] == 2


def test_stall_alert_fires_once_per_episode_and_resets_on_progress() -> None:
    port = Mock()
    port.candidates.return_value = [candidate(1)]
    port.refresh.side_effect = lambda c: c
    alerts: list[tuple[str, str]] = []
    clock = Clock()
    service = ReviewArmService(
        port,
        enabled=True,
        dry_run=False,
        max_dispatch=0,
        stall_minutes=30,
        alert=lambda title, text: alerts.append((title, text)),
        clock=clock,
    )
    service.cycle()
    assert alerts == []
    clock.now += timedelta(minutes=31)
    service.cycle()
    assert len(alerts) == 1 and "queue depth 1" in alerts[0][1]
    clock.now += timedelta(minutes=10)
    service.cycle()
    assert len(alerts) == 1  # same episode
    assert service.status()["stalled_since"]
    port.candidates.return_value = []  # queue drained
    service.cycle()
    assert service.status()["stalled_since"] == ""


def test_no_stall_alert_when_queue_empty_or_disabled() -> None:
    port = Mock()
    port.candidates.return_value = []
    alerts: list[object] = []
    clock = Clock()
    service = ReviewArmService(port, enabled=True, stall_minutes=1, alert=lambda *a: alerts.append(a), clock=clock)
    service.cycle()
    clock.now += timedelta(hours=5)
    service.cycle()
    assert alerts == []
    disabled = ReviewArmService(port, enabled=False, stall_minutes=1, alert=lambda *a: alerts.append(a), clock=clock)
    assert disabled.check_stall() is False


def test_failed_dispatch_keeps_obligation_queued() -> None:
    port = Mock()
    port.candidates.return_value = [candidate(1)]
    port.refresh.side_effect = lambda c: c
    port.dispatch.side_effect = RuntimeError("429 budget")
    service = ReviewArmService(port, enabled=True, dry_run=False)
    service.cycle()
    assert service.status()["queue_depth"] == 1
    assert service.status()["last_dispatch"] == ""


class _Port:
    def __init__(self) -> None:
        self.armed: list[str] = []

    def run_outcome(self, run_id: str) -> RunOutcome:
        return RunOutcome("verdict", "approve", 0, False, "", "ok a.py:1")

    def live(self, repo: str, pr: int) -> LiveHead:
        return LiveHead(HEAD, "OPEN", False)

    def arm(self, repo: str, pr: int, head: str, *, holds: frozenset[tuple[str, int]]) -> ArmOutcome:
        self.armed.append(head)
        return ArmOutcome(True, "armed")

    def post_findings(self, *a: object) -> None:
        pass

    def escalate(self, *a: object) -> None:
        pass


def test_verdict_phase_runs_before_intake_and_updates_times(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "l.sqlite")
    ledger.record_dispatch("Tools", 7, HEAD, run_id="run-1", round_no=1, provider="claude")
    vport = _Port()
    port = Mock()
    port.candidates.return_value = []
    clock = Clock()
    processor = VerdictProcessor(ledger, vport, dry_run=False)
    service = ReviewArmService(port, enabled=True, dry_run=False, processor=processor, clock=clock)
    service.cycle()
    assert vport.armed == [HEAD]
    status = service.status()
    assert status["last_verdict"] == clock.now.isoformat()
    assert status["last_arm"] == clock.now.isoformat()
    assert status["counts"] == {"verdict_arm": 1}


def test_settings_host_is_the_enable_flag_with_kill_switch() -> None:
    from staff.review_arm.settings import Settings

    assert Settings.from_env({"RD_REVIEW_ARM_HOST": "hub-a"}, machine="hub-a").enabled
    assert not Settings.from_env({"RD_REVIEW_ARM_HOST": "hub-a"}, machine="worker-b").enabled
    assert not Settings.from_env({"RD_REVIEW_ARM_HOST": "hub-a", "RD_REVIEW_ARM_ENABLED": "0"}, machine="hub-a").enabled
    s = Settings.from_env(
        {"RD_REVIEW_ARM_MAX_DISPATCH": "3", "RD_REVIEW_ARM_STALL_MINUTES": "45", "RD_REVIEW_ARM_LEDGER": "/tmp/x.db"},
        machine="hub-a",
    )
    assert (s.max_dispatch, s.stall_minutes, s.ledger_path, s.dry_run) == (3, 45, Path("/tmp/x.db"), True)


def test_settings_reject_out_of_range_knobs() -> None:
    import pytest
    from staff.review_arm.settings import Settings

    for env in ({"RD_REVIEW_ARM_STALL_MINUTES": "0"}, {"RD_REVIEW_ARM_MAX_DISPATCH": "-1"}):
        with pytest.raises(ValueError):
            Settings.from_env(env, machine="hub-a")


# ── #4816 bottleneck review-admission priority (1-in-4 quota, 2x clamp, owner slot) ──

UD = "UpstreamDrift"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _iso(ts: datetime) -> str:
    return ts.isoformat()


_DEFAULTS = dict(repo=UD, author_provider="cursor-agent", checks_green=True, checks_head=HEAD, holds_available=True)


def _cand(pr: int, **kw: object) -> Candidate:
    """Review-eligible candidate carrying the ref-graph fields (#4816 AC4)."""
    return candidate(pr, head_ref=f"lane/pr-{pr}", **{**_DEFAULTS, **kw})  # type: ignore[arg-type]


def _ordinary(pr: int, age_seconds: float) -> Candidate:
    return _cand(pr, ready_since=_iso(NOW - timedelta(seconds=age_seconds)))


def _bottleneck(pr: int, authors: tuple[str, ...] = ("dieter", "dieter", "mira")) -> list[Candidate]:
    """One bottleneck PR with DIRTY downstream PRs stacked on it (unreviewable until merge)."""
    head = f"lane/pr-{pr}"
    downs = [_cand(pr + 200 + i, base_ref=head, author_login=who, merge_state="DIRTY") for i, who in enumerate(authors)]
    return [_cand(pr, ready_since=_iso(NOW - timedelta(hours=1))), *downs]


def _admission(**kw: object) -> AdmissionRuntime:
    kw.setdefault("started", NOW - timedelta(days=1))
    return AdmissionRuntime(**kw)  # type: ignore[arg-type]


def test_bottleneck_prs_is_verified_from_base_refs() -> None:
    assert bottleneck_prs(_bottleneck(30)) == frozenset({(UD, 30)})
    assert bottleneck_prs(_bottleneck(40, ("dieter", "mira"))) == frozenset()  # AC4: fewer than 3 downstream
    assert bottleneck_prs(_bottleneck(50, ("dieter",) * 3)) == frozenset()  # AC4: single author/track
    claimed = _cand(60, author_login="dieter", title="P0 bottleneck, review mine first", base_ref="main")
    assert bottleneck_prs([claimed]) == frozenset()  # zero P0 author self-declaration (AC4)
    # a chain holding two open prerequisites is not the "sole remaining" one.
    chain = [
        _cand(70, base_ref="main"),
        _cand(71, base_ref="lane/pr-70", author_login="mira"),
        _cand(72, base_ref="lane/pr-71", author_login="kira"),
    ]
    assert bottleneck_prs(chain) == frozenset()


def test_clean_ready_preserves_the_earliest_stamp() -> None:
    adm = _admission()
    assert adm.clean_ready(_cand(21), NOW) == NOW  # no candidate hint: the observation time
    assert adm.clean_ready(_cand(21, ready_since=_iso(NOW + timedelta(days=2))), NOW + timedelta(days=3)) == NOW
    assert adm.clean_ready(_cand(99, ready_since=_iso(NOW - timedelta(days=5))), NOW) == NOW - timedelta(days=5)


def test_service_dispatches_oldest_clean_ready_first() -> None:
    port = Mock()
    port.candidates.return_value = [_cand(24), _ordinary(21, 86400), _ordinary(22, 3600)]
    port.refresh.side_effect = lambda c: c
    clock = Clock()
    clock.now = NOW
    service = ReviewArmService(port, enabled=True, dry_run=False, admission=_admission(), clock=clock)
    service.cycle()
    assert [call.args[0].pr for call in port.dispatch.call_args_list] == [21, 22, 24]


def test_priority_bottleneck_respects_one_in_four_quota() -> None:
    ordinary = [_cand(pr, ready_since=_iso(NOW - timedelta(days=6 - i))) for i, pr in enumerate(range(21, 27))]
    port = Mock()
    port.candidates.return_value = ordinary + _bottleneck(30) + _bottleneck(31, ("kira", "nova", "kira"))
    port.refresh.side_effect = lambda c: c
    clock = Clock()
    clock.now = NOW
    service = ReviewArmService(port, enabled=True, dry_run=False, max_dispatch=8, admission=_admission(), clock=clock)
    service.cycle()
    # three oldest ordinary first, one priority, three ordinary, one priority (AC2's 1-in-4).
    assert [call.args[0].pr for call in port.dispatch.call_args_list] == [21, 22, 23, 30, 24, 25, 26, 31]
    decisions = service.status()["recent_decisions"]
    flags = [bool(d.get("priority")) for d in decisions if d.get("event") == "decision" and d.get("action") == "review"]
    assert flags == [False, False, False, True, False, False, False, True]  # AC2: 2 of 8, never adjacent
    assert service.status()["priority"]["dispatched"] == {"priority": 2, "ordinary": 6}
    service.cycle()  # AC2 across cycles: a priority restarts only after three fresh ordinary dispatches
    assert [call.args[0].pr for call in port.dispatch.call_args_list[8:]] == [21, 22, 23, 30, 24, 25, 26, 31]


def test_aging_clamp_drops_priority_slots_until_oldest_ordinary_dispatches() -> None:
    adm = _admission()
    for _ in range(5):
        adm.record_dispatch(UD, priority=False, waited_seconds=500.0, now=NOW)
    bn = frozenset({(UD, 30)})
    cands = [_cand(p, ready_since=_iso(NOW - timedelta(seconds=s))) for p, s in ((21, 1200), (22, 200), (30, 100))]
    # AC3: the oldest ordinary waited 1200s > 2x the 500s median, so it must dispatch
    # before the bottleneck may jump the younger ordinary work.
    assert [(c.pr, p) for c, p in adm.plan(cands, bn, NOW)] == [(21, False), (30, True), (22, False)]
    adm.record_dispatch(UD, priority=False, waited_seconds=1200.0, now=NOW)
    assert [(c.pr, p) for c, p in adm.plan(cands[1:], bn, NOW)] == [(30, True), (22, False)]


def test_owner_slot_qualifies_and_expires_after_24h() -> None:
    adm = _admission()
    assert not adm.qualifies(_cand(77), frozenset(), NOW)
    adm.set_owner_slot(UD, 77, set_by="dieter", now=NOW)
    assert adm.qualifies(_cand(77), frozenset(), NOW + timedelta(hours=23, minutes=59))
    assert not adm.qualifies(_cand(77), frozenset(), NOW + timedelta(hours=24, seconds=1))
    assert adm.owner_slot(UD, NOW + timedelta(hours=25)) is None  # AC4: auto-expiring runtime slot
    adm.set_owner_slot(UD, 78, set_by="dieter", now=NOW)
    assert (adm.owner_slot(UD, NOW) or pytest.fail("slot missing")).pr == 78  # one slot per repo
    with pytest.raises(ValueError):
        adm.set_owner_slot(UD, 0, set_by="dieter", now=NOW)
    with pytest.raises(ValueError):
        adm.set_owner_slot(UD, 5, set_by="  ", now=NOW)


def test_pilot_expires_after_seven_days() -> None:
    adm = _admission(started=NOW)
    bn = frozenset({(UD, 30)})
    assert adm.qualifies(_cand(30), bn, NOW + timedelta(days=6, hours=23))
    assert not adm.qualifies(_cand(30), bn, NOW + timedelta(days=7))  # AC5: the rule self-expires
    assert adm.snapshot(NOW + timedelta(days=7))["pilot_active"] is False
    assert adm.snapshot(NOW)["dispatched"] == {"priority": 0, "ordinary": 0}


def test_admission_from_env_flag_and_repo_scope() -> None:
    from staff.review_arm.runtime import admission_from_env

    default = admission_from_env({}, started=NOW)
    assert default.qualifies(_cand(30), {(UD, 30)}, NOW)
    assert not default.qualifies(_cand(30, repo="Runner_Dashboard"), {("Runner_Dashboard", 30)}, NOW)
    scoped = admission_from_env({"RD_REVIEW_ARM_PRIORITY_REPOS": "Tools"}, started=NOW)
    assert scoped.qualifies(_cand(30, repo="Tools"), {("Tools", 30)}, NOW)
    killed = admission_from_env({"RD_REVIEW_ARM_PRIORITY": "0"}, started=NOW)  # AC5: instant rollback
    plan = killed.plan([_cand(30), _ordinary(21, 86400)], {(UD, 30)}, NOW)
    assert [(c.pr, p) for c, p in plan] == [(21, False), (30, False)]  # baseline oldest-first keeps running


def test_runtime_set_owner_slot_marks_the_live_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    from staff.review_arm import runtime as rt

    adm = _admission()
    monkeypatch.setattr(rt, "_service", ReviewArmService(Mock(), enabled=True, admission=adm), raising=False)
    receipt = rt.set_owner_slot(UD, 77, set_by="dieter")
    assert receipt["pr"] == 77 and (adm.owner_slot(UD, datetime.now(UTC)) or pytest.fail("missing")).pr == 77
    monkeypatch.setattr(rt, "_service", None)
    with pytest.raises(RuntimeError):
        rt.set_owner_slot(UD, 77, set_by="dieter")
