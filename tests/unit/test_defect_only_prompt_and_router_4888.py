"""Defect-only prompts and Codex/Neon/Opus routing bounds (#4888)."""

from __future__ import annotations

from pathlib import Path

import pytest
from staff.review import (
    DEFECT_ONLY_REVIEW_POLICY,
    PROVIDER_FAMILY,
    Finding,
    build_exact_head_review_prompt,
    build_re_review_prompt,
    build_review_prompt,
    normalize_defect_only_verdict,
    select_reviewers_for_risk_tier,
)
from staff.review_arm.playbook import classify_risk, load_playbook

pytestmark = pytest.mark.unit

_CONFIG = Path(__file__).resolve().parents[2] / "config" / "review_playbook.json"
_HEAD = "b" * 40
_DIFF = "--- a/backend/x.py\n+++ b/backend/x.py\n-old\n+new\n"


def _cfg():
    return load_playbook(_CONFIG)


@pytest.mark.parametrize("builder", [build_review_prompt, build_exact_head_review_prompt, build_re_review_prompt])
def test_defect_only_policy_present_in_static_system_prompt_before_volatile_diff(builder) -> None:
    prompt = builder(pr=4888, repo="Runner_Dashboard", head_sha=_HEAD, diff=_DIFF, file_paths=("backend/x.py",))
    assert DEFECT_ONLY_REVIEW_POLICY in prompt.system
    # #5097: the cacheable prefix carries policy and role only, never PR metadata.
    assert _HEAD not in prompt.system and _DIFF not in prompt.system and "backend/x.py" not in prompt.system
    assert _HEAD in prompt.user and _DIFF in prompt.user and "backend/x.py" in prompt.user
    assert prompt.system.index(DEFECT_ONLY_REVIEW_POLICY) < len(prompt.system)


@pytest.mark.parametrize(
    ("raw", "severities", "expected"),
    [
        ("APPROVE", ("P1",), "REQUEST_CHANGES"),
        ("approve", ("P0",), "REQUEST_CHANGES"),
        ("APPROVE", ("P2", "P3"), "APPROVE"),
        ("approve", (), "APPROVE"),
        ("REQUEST-CHANGES", (), "REQUEST_CHANGES"),
        ("changes_requested", (), "REQUEST_CHANGES"),
        ("COMMENT", (), "COMMENT"),
        ("definitely-not-a-verdict", (), "REQUEST_CHANGES"),
    ],
)
def test_approve_with_p0_or_p1_finding_normalizes_to_request_changes(
    raw: str, severities: tuple[str, ...], expected: str
) -> None:
    findings = [Finding(severity=s, summary="evidence") for s in severities]
    assert normalize_defect_only_verdict(raw, findings) == expected


def test_router_selects_two_independent_families_excluding_author() -> None:
    risk = classify_risk(_cfg(), "Runner_Dashboard", ("backend/auth/tokens.py",), ())
    sel = select_reviewers_for_risk_tier(
        repo="Runner_Dashboard",
        author_provider="claude",
        author_model="claude-opus-5-5",
        risk_req=risk,
    )
    assert sel.action == "dispatch"
    assert "claude" not in sel.providers
    families = {PROVIDER_FAMILY[p] for p in sel.providers if p in PROVIDER_FAMILY}
    assert {"openai", "google"} <= families and len(sel.providers) == 2
    assert sel.models["antigravity"] == "gemini-4-neon"


def test_restricted_repo_drops_neon_and_antigravity_and_blocks_same_provider_for_high_risk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("staff.role_provider_chains.is_antigravity_restricted_repo", lambda _repo: True)
    high = classify_risk(_cfg(), "Runner_Dashboard", (".github/workflows/ci.yml",), ())
    blocked = select_reviewers_for_risk_tier(
        repo="Runner_Dashboard",
        author_provider="claude",
        author_model="claude-opus-5-5",
        risk_req=high,
        cooling_providers=("codex",),
    )
    assert blocked.action == "cooldown_hold"
    assert blocked.same_provider is False and blocked.providers == ()

    standard = classify_risk(_cfg(), "Runner_Dashboard", ("frontend/src/App.tsx",), ())
    alternate = select_reviewers_for_risk_tier(
        repo="Runner_Dashboard",
        author_provider="claude",
        author_model="claude-opus-5-5",
        risk_req=standard,
        cooling_providers=("codex",),
    )
    assert alternate.action == "dispatch"
    assert alternate.same_provider is True and alternate.fallback_mode == "same_provider_haiku"
    assert alternate.providers == ("claude",) and alternate.models["claude"] == "haiku"


def test_cursor_agent_skipped_without_scope_and_requires_explicit_model_when_scoped() -> None:
    standard = classify_risk(_cfg(), "Runner_Dashboard", ("frontend/src/App.tsx",), ())
    unscoped = select_reviewers_for_risk_tier(
        repo="Runner_Dashboard",
        author_provider="codex",
        author_model="gpt-6.1-sol",
        risk_req=standard,
        cooling_providers=("claude", "antigravity"),
        has_scope=False,
    )
    assert "cursor-agent" not in unscoped.providers

    scoped = select_reviewers_for_risk_tier(
        repo="Runner_Dashboard",
        author_provider="codex",
        author_model="gpt-6.1-sol",
        risk_req=standard,
        cooling_providers=("claude", "antigravity"),
        has_scope=True,
    )
    assert scoped.providers == ("cursor-agent",)
    assert scoped.models["cursor-agent"]  # explicit model slug for #5100 attribution
