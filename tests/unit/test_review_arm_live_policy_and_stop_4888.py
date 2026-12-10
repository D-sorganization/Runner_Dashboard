"""Live playbook policy and Bayesian auto-revert (#4888)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from coordination.merge_shepherd_exact_head import HeadReviewPass
from staff.review_arm.playbook import PlaybookConfig, PreconditionGate, load_playbook
from staff.review_arm.policy import Candidate, ReviewArmPolicy
from staff.review_arm.sequential_stop import PlaybookAutoRevertEvent, SequentialStopEvaluator
from staff.review_arm.service import ReviewArmService

pytestmark = pytest.mark.unit

_CONFIG = Path(__file__).resolve().parents[2] / "config" / "review_playbook.json"
T0 = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
_HEAD = "c" * 40
_OLD_HEAD = "d" * 40


def _cfg() -> PlaybookConfig:
    return load_playbook(_CONFIG)


def _enabled_cfg() -> PlaybookConfig:
    gate = PreconditionGate(
        issue_ref="#4897",
        required_verdict="PASS",
        recorded_verdict="PASS",
        recorded_by="barb",
        recorded_head_sha="e" * 40,
        recorded_at="2026-12-10T12:00:00+00:00",
        evidence_ref="https://github.com/D-sorganization/Runner_Dashboard/issues/4897#issuecomment-1",
    )
    return replace(_cfg(), enabled=True, precondition_gate=gate)


def _pass(provider: str, *, head: str = _HEAD, verdict: str = "approve", model: str = "") -> HeadReviewPass:
    return HeadReviewPass(
        pr=4888,
        head_sha=head,
        verdict=verdict,
        recorded_at=datetime.now(UTC).isoformat(),
        reviewer_model=model,
        reviewer_provider=provider,
    )


def _candidate(**overrides: object) -> Candidate:
    values: dict[str, object] = {
        "repo": "Runner_Dashboard",
        "pr": 4888,
        "head_sha": _HEAD,
        "author_provider": "claude",
        "author_login": "d-sorgclaudeagent[bot]",
        "merge_state": "CLEAN",
        "checks_green": True,
        "checks_head": _HEAD,
        "holds_available": True,
        "approved": True,
        "file_paths": (".github/workflows/ci.yml",),
        "review_passes": (_pass("codex"), _pass("antigravity")),
    }
    values.update(overrides)
    return Candidate(**values)  # type: ignore[arg-type]


class _Port:
    def candidates(self):
        return ()

    def repos(self):
        return ()


def test_decide_when_disabled_preserves_legacy_single_pass_and_shadow() -> None:
    policy = ReviewArmPolicy(_cfg())
    decision = policy.decide(_candidate(review_passes=(_pass("codex"),)))
    assert decision.action == "arm" and decision.reason == "exact_head_approval"


def test_decide_when_enabled_enforces_exact_head_and_two_families_for_high_risk() -> None:
    policy = ReviewArmPolicy(_enabled_cfg())

    single = policy.decide(_candidate(review_passes=(_pass("codex"),)))
    assert single.action == "skip" and single.reason.startswith("family_quorum_short")

    stale = policy.decide(
        _candidate(review_passes=(_pass("codex", head=_OLD_HEAD), _pass("antigravity", head=_OLD_HEAD)))
    )
    assert stale.action == "skip" and stale.reason == "stale_head_approval"

    vetoed = policy.decide(
        _candidate(review_passes=(_pass("codex"), _pass("antigravity"), _pass("claude", verdict="changes_requested")))
    )
    assert vetoed.action == "skip" and vetoed.reason == "rejected_at_head"

    passed = policy.decide(_candidate(review_passes=(_pass("codex"), _pass("antigravity"))))
    assert passed.action == "arm"


def test_sequential_stop_breach_auto_reverts_playbook_and_surfaces_status(tmp_path: Path) -> None:
    cfg = _cfg()
    state_path = tmp_path / "review_playbook_stop.json"
    evaluator = SequentialStopEvaluator(cfg.pilot, last_update=T0, state_path=state_path)
    for i in range(30):
        evaluator.record_outcome(escaped_defect=True, observed_at=T0 + timedelta(minutes=i), pr=f"#{1000 + i}")

    event = evaluator.update_and_check(T0 + timedelta(hours=6))
    assert isinstance(event, PlaybookAutoRevertEvent)
    assert evaluator.auto_reverted is True
    assert event.samples == 30 and event.posterior_mean > 0.5
    assert event.triggering_prs and event.credible_low <= event.posterior_mean <= event.credible_high

    restarted = SequentialStopEvaluator(cfg.pilot, last_update=T0, state_path=state_path)
    assert restarted.auto_reverted is True  # a restart never silently re-enables the playbook

    service = ReviewArmService(
        _Port(), enabled=True, dry_run=True, playbook=_enabled_cfg(), sequential_evaluator=restarted
    )
    status = service.status()
    assert status["playbook_state"]["auto_reverted"] is True  # type: ignore[index]
    assert status["auto_revert_event"]["samples"] == 30  # type: ignore[index]

    reverted = ReviewArmPolicy(_enabled_cfg()).decide(
        _candidate(review_passes=(_pass("codex"),)), _enabled_cfg(), restarted
    )
    assert reverted.action == "arm"  # back on the legacy single-family policy
