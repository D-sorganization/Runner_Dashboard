"""Observation-only playbook comparison beside the live arm decision (#4888 slice 3).

The playbook stays ``enabled: false`` (RD#4887/#4897 gate it). These tests pin the
only thing the shadow slice may do: report what the playbook *would* require at a
head, without touching ``policy.decide`` or the merge gate.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from staff.review_arm.playbook import PlaybookConfig, load_playbook
from staff.review_arm.playbook_shadow import ShadowComparison, evaluate_shadow
from staff.review_arm.policy import Decision

pytestmark = pytest.mark.unit

_CONFIG = Path(__file__).resolve().parents[2] / "config" / "review_playbook.json"
NORMAL_PATH = "frontend/src/App.tsx"
AUTH_PATH = "backend/auth/tokens.py"
ARM = Decision("arm", "approved")


@pytest.fixture(scope="module")
def cfg() -> PlaybookConfig:
    return load_playbook(_CONFIG)


def _shadow(cfg: PlaybookConfig, **overrides: object) -> ShadowComparison:
    fields: dict[str, object] = {
        "repo": "Runner_Dashboard",
        "labels": (),
        "file_paths": (NORMAL_PATH,),
        "approved_providers": ("codex",),
        "fixed_after_review": False,
        "checks_green": True,
        "policy": ARM,
    }
    fields.update(overrides)
    return evaluate_shadow(cfg, **fields)  # type: ignore[arg-type]


def test_bundled_playbook_is_still_shadow_only(cfg: PlaybookConfig) -> None:
    """The comparison must not become the gate behind the owner's back."""
    assert cfg.enabled is False


def test_unknown_file_list_fails_closed_to_high_and_disagrees_with_arm(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, file_paths=None, approved_providers=("codex",))
    assert comparison.tier == "high"
    assert comparison.classes == ("paths-unavailable",)
    assert (comparison.playbook_action, comparison.playbook_needed) == ("review", 1)
    assert comparison.policy_action == "arm"
    assert comparison.agrees is False


def test_normal_change_with_one_family_agrees_with_arm(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg)
    assert (comparison.tier, comparison.classes) == ("normal", ())
    assert (comparison.playbook_action, comparison.playbook_reason) == ("merge", "normal_one_pass")
    assert comparison.agrees is True


def test_high_risk_needs_two_families_even_when_policy_armed(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, file_paths=(AUTH_PATH,), approved_providers=("codex",))
    assert comparison.tier == "high"
    assert "security" in comparison.classes
    assert (comparison.playbook_action, comparison.playbook_needed) == ("review", 1)
    assert comparison.agrees is False


def test_two_distinct_families_satisfy_the_high_tier(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, file_paths=(AUTH_PATH,), approved_providers=("codex", "claude"))
    assert (comparison.playbook_action, comparison.playbook_needed) == ("merge", 0)
    assert comparison.agrees is True


def test_the_same_family_twice_counts_once(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, file_paths=(AUTH_PATH,), approved_providers=("codex", "codex"))
    assert (comparison.playbook_action, comparison.playbook_needed) == ("review", 1)


def test_unknown_provider_counts_zero_families(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, file_paths=(AUTH_PATH,), approved_providers=("not-a-provider",))
    assert (comparison.playbook_action, comparison.playbook_needed) == ("review", 2)


def test_checks_not_green_waits_instead_of_merging(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, file_paths=(AUTH_PATH,), approved_providers=("codex", "claude"), checks_green=False)
    assert (comparison.playbook_action, comparison.playbook_reason) == ("wait", "checks_not_green")
    assert comparison.agrees is False


def test_post_fix_green_ci_merges_normal_without_an_extra_pass(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, fixed_after_review=True)
    assert (comparison.playbook_action, comparison.playbook_reason) == ("merge", "normal_post_fix_green_ci")


def test_post_fix_with_red_checks_waits(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, fixed_after_review=True, checks_green=False)
    assert (comparison.playbook_action, comparison.playbook_reason) == ("wait", "checks_not_green")


def test_policy_review_against_playbook_merge_is_a_disagreement(cfg: PlaybookConfig) -> None:
    comparison = _shadow(cfg, policy=Decision("review", "independent_reviewer", "codex"))
    assert comparison.policy_action == "review"
    assert comparison.playbook_action == "merge"
    assert comparison.agrees is False


def test_as_dict_exposes_the_comparison_verbatim(cfg: PlaybookConfig) -> None:
    data = _shadow(cfg, file_paths=(AUTH_PATH,), approved_providers=("codex",)).as_dict()
    assert data["tier"] == "high"
    assert data["classes"] == ("security",)
    assert data["policy_action"] == "arm"
    assert data["agrees"] is False
