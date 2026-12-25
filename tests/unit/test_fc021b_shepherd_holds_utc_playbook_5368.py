"""FC-021b (#5368): operator hold disarms, UTC timestamp ordering, and playbook self-review leak."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from coordination.merge_shepherd_pass import plan_repo_disarms
from staff.isa18_abnormal_alarms import pull_from_node
from staff.review import select_reviewers_for_risk_tier
from staff.review_arm.playbook import classify_risk, load_playbook, merge_requirement, parse_playbook

import scripts.merge_shepherd_pass as msp

pytestmark = pytest.mark.unit

_REPO = "D-sorganization/Runner_Dashboard"
_HEAD = "a" * 40
_PLAYBOOK_CONFIG = Path(__file__).resolve().parents[2] / "config" / "review_playbook.json"


def _clean_node(
    *,
    number: int = 500,
    armed: bool = True,
    queued: bool = False,
    committed_date: str = "2026-12-01T12:00:00Z",
    timeline_nodes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "state": "OPEN",
        "title": "clean pr",
        "isDraft": False,
        "headRefOid": _HEAD,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "author": {"login": "d-sorgagyagent[bot]"},
        "autoMergeRequest": {"merge_method": "squash"} if armed else None,
        "mergeQueueEntry": {"position": 1} if queued else None,
        "commits": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "commit": {
                        "committedDate": committed_date,
                        "statusCheckRollup": {"state": "SUCCESS"},
                    }
                }
            ],
        },
        "labels": {"nodes": []},
        "files": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"path": "backend/x.py", "additions": 1, "deletions": 1}],
        },
        "reviews": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "state": "APPROVED",
                    "body": f"PASS @{_HEAD}",
                    "commit": {"oid": _HEAD},
                    "author": {"login": "d-sorgcodexagent[bot]"},
                    "submittedAt": "2026-12-01T12:10:00Z",
                }
            ],
        },
        "comments": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "timelineItems": {"pageInfo": {"hasNextPage": False}, "nodes": list(timeline_nodes or [])},
    }


def test_active_hub_hold_produces_concrete_disarm_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Active hub holds must emit concrete DISARM actions for armed and queued PRs."""
    holds = [
        {
            "active": True,
            "kind": "schedule",
            "applies_to": ["repo:Runner_Dashboard"],
            "text": "Hold PR #500 pending operator sign-off",
        }
    ]
    armed_node = _clean_node(number=500, armed=True, queued=False)
    queued_node = _clean_node(number=500, armed=False, queued=True)
    unarmed_node = _clean_node(number=500, armed=False, queued=False)

    armed_disarms = plan_repo_disarms(_REPO, [armed_node], skip_list=frozenset(), holds=holds, live=True)
    assert len(armed_disarms) == 1
    assert armed_disarms[0].kind == "disarm"
    assert armed_disarms[0].strategy == "disarm"
    assert armed_disarms[0].pr_number == 500
    assert armed_disarms[0].detail == "hub_hold"

    queued_disarms = plan_repo_disarms(_REPO, [queued_node], skip_list=frozenset(), holds=holds, live=True)
    assert len(queued_disarms) == 1
    assert queued_disarms[0].kind == "disarm"
    assert queued_disarms[0].strategy == "disarm"
    assert queued_disarms[0].pr_number == 500
    assert queued_disarms[0].detail == "hub_hold"

    assert plan_repo_disarms(_REPO, [unarmed_node], skip_list=frozenset(), holds=holds, live=True) == []

    inactive_holds = [{**holds[0], "active": False}]
    assert plan_repo_disarms(_REPO, [armed_node], skip_list=frozenset(), holds=inactive_holds, live=True) == []

    monkeypatch.setattr(msp, "_graphql", lambda *args, **kwargs: {})
    monkeypatch.setattr(msp, "graphql_nodes", lambda payload: ([armed_node], 1, 0))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **kwargs: None)
    assert msp._revalidate_disarm(repo=_REPO, pr=500, head_sha=_HEAD, repo_root=msp.Path.cwd(), holds=holds) is True


def test_isa18_manual_dequeue_compares_parsed_utc_datetimes_not_strings() -> None:
    """ISA-18.2 manual dequeue ordering must compare UTC datetimes, not ISO strings."""
    # Dequeue BEFORE head commit: 'Z' > '.' lexicographically fooled string comparison.
    before_head = _clean_node(
        number=501,
        armed=False,
        committed_date="2026-12-01T12:00:00.500Z",
        timeline_nodes=[{"createdAt": "2026-12-01T12:00:00Z", "reason": "MANUAL"}],
    )
    assert pull_from_node(before_head).manual_dequeue is False

    # Dequeue AFTER head commit: '.' < 'Z' lexicographically fooled string comparison.
    after_head = _clean_node(
        number=502,
        armed=False,
        committed_date="2026-12-01T12:00:00Z",
        timeline_nodes=[{"createdAt": "2026-12-01T12:00:00.500Z", "reason": "MANUAL"}],
    )
    assert pull_from_node(after_head).manual_dequeue is True

    # Equal instant expressed in a different timezone offset is not after head.
    same_instant = _clean_node(
        number=503,
        armed=False,
        committed_date="2026-12-01T04:00:00-08:00",
        timeline_nodes=[{"createdAt": "2026-12-01T12:00:00.000Z", "reason": "MANUAL"}],
    )
    assert pull_from_node(same_instant).manual_dequeue is False


def test_playbook_forbids_self_review_fallback_and_enforces_cross_family_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The review playbook must never allow self-review fallback and must exclude the author family."""
    import json

    raw = json.loads(_PLAYBOOK_CONFIG.read_text(encoding="utf-8"))
    cfg = load_playbook(_PLAYBOOK_CONFIG)
    assert cfg.allow_same_provider_fallback_standard is False

    raw_with_fallback = {**raw, "allow_same_provider_fallback_standard": True}
    with pytest.raises(ValueError, match="allow_same_provider_fallback_standard"):
        parse_playbook(raw_with_fallback)

    monkeypatch.setattr("staff.role_provider_chains.is_antigravity_restricted_repo", lambda _repo: True)
    normal_risk = classify_risk(cfg, "Runner_Dashboard", ("frontend/src/App.tsx",), ())
    sel = select_reviewers_for_risk_tier(
        repo="Runner_Dashboard",
        author_provider="claude",
        author_model="claude-opus-5-5",
        risk_req=normal_risk,
        cooling_providers=("codex",),
    )
    assert sel.action == "cooldown_hold"
    assert sel.providers == ()
    assert sel.same_provider is False

    with pytest.raises(ValueError, match="allow_same_provider_fallback_standard"):
        select_reviewers_for_risk_tier(
            repo="Runner_Dashboard",
            author_provider="claude",
            author_model="claude-opus-5-5",
            risk_req=normal_risk,
            cooling_providers=("codex",),
            allow_same_provider_fallback_standard=True,
        )

    self_approved = merge_requirement(
        cfg,
        normal_risk,
        approved_providers=("claude",),
        author_provider="claude",
        fixed_after_review=False,
        checks_green=True,
    )
    assert self_approved.action == "review"
    assert self_approved.needed == 1

    cross_approved = merge_requirement(
        cfg,
        normal_risk,
        approved_providers=("codex",),
        author_provider="claude",
        fixed_after_review=False,
        checks_green=True,
    )
    assert cross_approved.action == "merge"
