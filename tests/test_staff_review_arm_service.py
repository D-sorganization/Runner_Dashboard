"""Service status, dispatch cap and stall alert (Refs #4249)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from staff.review_arm.armer import ArmOutcome
from staff.review_arm.ledger import Ledger
from staff.review_arm.playbook_shadow import ShadowComparison
from staff.review_arm.policy import Candidate, Decision, LiveHead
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
    assert status["counts"] == {"review": 2, "dispatch_cap_defer": 2, "clean_unarmed": 4}
    assert status["queue_depth"] == 2


def test_clean_unarmed_counts_candidates_deferred_by_the_dispatch_cap() -> None:
    """#4773: the pending-work gauge must not depend on how far the decision path got."""
    port = Mock()
    port.candidates.return_value = [candidate(n) for n in range(1, 4)]
    service = ReviewArmService(port, enabled=True, dry_run=False, max_dispatch=0)
    service.cycle()
    counts = service.status()["counts"]
    assert counts["dispatch_cap_defer"] == 3
    assert counts["clean_unarmed"] == 3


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


def _storm_port(n_clean_escalations: int, extra_skips: int = 0) -> Mock:
    """Mock port yielding CLEAN-head round-cap escalations plus skipped filler."""
    port = Mock()
    rows = [
        candidate(100 + i, head_sha=f"{i:040x}", checks_head=f"{i:040x}", prior_runs=5, merge_state="CLEAN")
        for i in range(n_clean_escalations)
    ]
    rows += [
        candidate(500 + j, head_sha=f"{j:039d}a", checks_head=f"{j:039d}a", armed=True) for j in range(extra_skips)
    ]
    port.candidates.return_value = rows
    return port


def _stall_service(port: Mock, alerts: list, clock: Clock) -> ReviewArmService:
    return ReviewArmService(
        port,
        enabled=True,
        dry_run=False,
        stall_minutes=30,
        max_dispatch=0,
        alert=lambda title, text: alerts.append((title, text)),
        clock=clock,
    )


def test_source_error_stalls_even_with_zero_queue_depth() -> None:
    port = Mock()
    port.candidates.side_effect = RuntimeError("GraphQL unavailable")
    alerts: list[tuple[str, str]] = []
    clock = Clock()
    service = _stall_service(port, alerts, clock)
    service.cycle()
    clock.now += timedelta(minutes=29)
    service.cycle()
    assert alerts == []  # still inside the stall window
    clock.now += timedelta(minutes=3)
    service.cycle()
    assert len(alerts) == 1 and alerts[0][0] == "review-arm stalled"
    assert "source error" in alerts[0][1]
    assert service.status()["stalled_since"]
    port.candidates.side_effect = None
    port.candidates.return_value = []
    service.cycle()
    assert service.status()["stalled_since"] == ""  # recovered: source_error count cleared


def test_escalation_storm_stalls_with_zero_queue_depth() -> None:
    port = _storm_port(10)
    alerts: list[tuple[str, str]] = []
    clock = Clock()
    service = _stall_service(port, alerts, clock)
    service.cycle()
    assert service.status()["queue_depth"] == 0
    assert service.status()["escalation_ratio"] == 1.0
    clock.now += timedelta(minutes=31)
    service.cycle()
    assert len(alerts) == 1
    assert "escalation storm" in alerts[0][1]


def test_escalation_storm_needs_both_head_count_and_ratio() -> None:
    for kwargs in ({"n_clean_escalations": 9}, {"n_clean_escalations": 10, "extra_skips": 31}):
        alerts: list[tuple[str, str]] = []
        clock = Clock()
        service = _stall_service(_storm_port(**kwargs), alerts, clock)
        service.cycle()
        clock.now += timedelta(hours=2)
        service.cycle()
        assert alerts == [], kwargs  # 9 < 10 distinct heads; 10/41 < 30% ratio


def test_last_complete_scan_marks_grouped_repos_and_counts_clean_unarmed() -> None:
    port = Mock()
    port.candidates.return_value = [
        candidate(1, repo="Runner_Dashboard"),  # CLEAN unarmed -> counted
        candidate(2, repo="UpstreamDrift", merge_state="DIRTY"),
        candidate(3, repo="UpstreamDrift", armed=True),
    ]
    clock = Clock()
    service = ReviewArmService(port, enabled=True, dry_run=True, clock=clock)
    service.cycle()
    status = service.status()
    assert status["last_complete_scan"]["Runner_Dashboard"] == clock.now.isoformat()
    assert status["last_complete_scan"]["UpstreamDrift"] == clock.now.isoformat()
    assert status["counts"]["clean_unarmed"] == 1
    assert status["escalation_ratio"] == 0.0


def test_last_complete_scan_skips_repo_whose_scan_raised() -> None:
    port = Mock()

    def rows():
        yield candidate(1, repo="Runner_Dashboard")
        yield candidate(2, repo="UpstreamDrift")
        raise RuntimeError("snapshot truncated")

    port.candidates.side_effect = rows
    clock = Clock()
    service = ReviewArmService(port, enabled=True, dry_run=True, clock=clock)
    service.cycle()
    scans = service.status()["last_complete_scan"]
    assert scans["Runner_Dashboard"] == clock.now.isoformat()
    assert "UpstreamDrift" not in scans


def test_settings_host_is_the_enable_flag_with_kill_switch() -> None:
    from staff.review_arm.settings import Settings

    # RD #4809: the dispatch cap stays at 5 until Board Item A liveness holds >=8/12 green.
    assert Settings().max_dispatch == 5
    assert Settings.from_env({}, machine="hub-a").max_dispatch == 5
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


# --- #4888: observation-only playbook shadow beside the arm decision ---


def _comparison(*, agrees: bool) -> ShadowComparison:
    return ShadowComparison(
        tier="normal",
        classes=(),
        playbook_action="merge" if agrees else "review",
        playbook_reason="normal_one_pass" if agrees else "normal_needs_review",
        playbook_needed=0 if agrees else 1,
        policy_action="arm",
        policy_reason="approved",
        agrees=agrees,
    )


def test_shadow_is_consulted_only_for_arm_decisions() -> None:
    port = Mock()
    port.candidates.return_value = [candidate(), candidate(43, approved=True)]
    seen: list[tuple[int, str]] = []

    def shadow(c: Candidate, decision: Decision) -> ShadowComparison | None:
        seen.append((c.pr, decision.action))
        return None

    service = ReviewArmService(port, enabled=True, dry_run=True, shadow=shadow)
    service.cycle()
    assert seen == [(43, "arm")]
    assert service.status()["counts"]["shadow_unavailable"] == 1


def test_shadow_agreement_is_counted_and_journalled() -> None:
    port = Mock()
    port.candidates.return_value = [candidate(43, approved=True)]
    service = ReviewArmService(port, enabled=True, dry_run=True, shadow=lambda _c, _d: _comparison(agrees=True))
    service.cycle()
    counts = service.status()["counts"]
    assert counts["shadow_agree"] == 1
    assert "shadow_disagree" not in counts
    note = next(d for d in service.status()["recent_decisions"] if d["event"] == "shadow")
    assert (note["tier"], note["agrees"], note["playbook"], note["policy"]) == (
        "normal",
        True,
        "merge:normal_one_pass",
        "arm:approved",
    )


def test_shadow_disagreement_never_changes_the_arm_decision() -> None:
    port = Mock()
    port.candidates.return_value = [candidate(43, approved=True)]
    port.refresh.side_effect = lambda c: c
    service = ReviewArmService(port, enabled=True, dry_run=False, shadow=lambda _c, _d: _comparison(agrees=False))
    service.cycle()
    assert service.status()["counts"]["shadow_disagree"] == 1
    assert port.arm.call_count == 1


def test_shadow_failure_is_counted_and_the_arm_still_happens() -> None:
    port = Mock()
    port.candidates.return_value = [candidate(43, approved=True)]
    port.refresh.side_effect = lambda c: c

    def shadow(_c: Candidate, _d: Decision) -> ShadowComparison | None:
        raise RuntimeError("ledger read failed")

    service = ReviewArmService(port, enabled=True, dry_run=False, shadow=shadow)
    service.cycle()
    assert service.status()["counts"]["shadow_error"] == 1
    assert port.arm.call_count == 1
