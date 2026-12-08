"""Shadow agreement evidence from the review-arm decision journal (#4888).

Slice 3 journals one observation per ``arm`` decision. The pilot gate (RD#4887/#4897)
needs the disagreement rate over that journal, not only the per-cycle counters that
the next cycle overwrites. These tests pin a pure summariser and its read-only
publication on the review-arm status surface; the playbook stays ``enabled: false``.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock

import pytest
from staff.review_arm.playbook_shadow import ShadowComparison, summarize_shadow
from staff.review_arm.policy import Candidate
from staff.review_arm.service import ReviewArmService

pytestmark = pytest.mark.unit

HEAD = "b" * 40


def _shadow_event(*, agrees: bool | None, status: str | None = None) -> dict[str, object]:
    event: dict[str, object] = {
        "at": "2026-12-08T00:00:00+00:00",
        "event": "shadow",
        "repo": "Runner_Dashboard",
        "pr": 1,
    }
    if status is not None:
        event["status"] = status
    if agrees is not None:
        event["agrees"] = agrees
    return event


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


def _candidate() -> Candidate:
    base = Candidate(
        "Runner_Dashboard",
        7,
        HEAD,
        author_provider="cursor-agent",
        checks_green=True,
        checks_head=HEAD,
        holds_available=True,
    )
    return replace(base, approved=True)


def test_empty_journal_has_no_rate() -> None:
    summary = summarize_shadow([])
    assert (summary.agree, summary.disagree, summary.unavailable, summary.compared) == (0, 0, 0, 0)
    assert summary.disagreement_rate is None


def test_non_shadow_events_are_ignored() -> None:
    summary = summarize_shadow([{"event": "decision", "action": "arm"}, _shadow_event(agrees=True)])
    assert summary.compared == 1
    assert summary.disagreement_rate == 0.0


def test_counts_agreement_disagreement_and_unavailable() -> None:
    entries = [
        _shadow_event(agrees=True),
        _shadow_event(agrees=False),
        _shadow_event(agrees=False),
        _shadow_event(agrees=None, status="unavailable"),
    ]
    summary = summarize_shadow(entries)
    assert (summary.agree, summary.disagree, summary.unavailable) == (1, 2, 1)
    assert summary.compared == 3
    assert summary.disagreement_rate == pytest.approx(2 / 3)


def test_malformed_agrees_is_not_counted_as_a_comparison() -> None:
    summary = summarize_shadow([{"event": "shadow", "agrees": "yes"}, {"event": "shadow"}])
    assert summary.compared == 0
    assert summary.disagreement_rate is None


def test_as_dict_is_json_ready_and_matches_the_properties() -> None:
    summary = summarize_shadow([_shadow_event(agrees=True), _shadow_event(agrees=False)])
    assert summary.as_dict() == {
        "agree": 1,
        "disagree": 1,
        "unavailable": 0,
        "compared": 2,
        "disagreement_rate": 0.5,
    }


def test_status_publishes_shadow_evidence_for_arm_decisions() -> None:
    port = Mock()
    port.candidates.return_value = [_candidate()]
    port.refresh.side_effect = lambda c: c
    service = ReviewArmService(port, enabled=True, dry_run=True, shadow=lambda _c, _d: _comparison(agrees=False))
    service.cycle()
    assert service.status()["shadow_evidence"] == {
        "agree": 0,
        "disagree": 1,
        "unavailable": 0,
        "compared": 1,
        "disagreement_rate": 1.0,
    }
