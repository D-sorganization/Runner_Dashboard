"""Dieter-approved staff role provider chains (2026-11-13)."""

from __future__ import annotations

import pytest
from staff.provider_failover_config import FailoverStep, resolve_failover_chain
from staff.role_provider_chains import (
    enrich_role_provider_policy,
    infer_author_provider_from_branch,
    is_antigravity_restricted_repo,
    reset_role_provider_chains_cache,
)
from staff.role_spec import parse_role

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_cfg() -> None:
    reset_role_provider_chains_cache()


def test_enrich_applies_chain_when_yaml_has_no_failover_chain() -> None:
    raw = {
        "name": "night-watch",
        "title": "Night Watch",
        "providers": ["codex", "cursor-agent", "claude"],
    }
    enriched = enrich_role_provider_policy(raw)
    chain = enriched["retry"]["failover_chain"]
    assert [s["provider"] for s in chain] == ["codex", "claude", "cursor-agent"]
    assert enriched["providers"] == ["codex", "claude", "cursor-agent"]


def test_routine_roles_avoid_opus_and_exclude_subq() -> None:
    """Routine roles may use lighter Claude models, but approved chains stay untouched."""
    from pathlib import Path

    from staff.role_provider_chains import approved_chain_for_role, failover_steps_for_providers

    cfg_path = Path(__file__).resolve().parents[2] / "config" / "staff_role_provider_chains.json"
    raw_txt = cfg_path.read_text(encoding="utf-8")
    assert "subq" not in raw_txt.lower()

    routine_haiku_roles = (
        "fleet-watch",
        "night-watch",
        "sanitation",
        "maintenance",
        "fleet-curator",
        "bean-counter",
        "postman",
        "librarian",
        "research-scout",
        "oss-scout",
        "tooling-scout",
        "ad-hoc",
        "disciple",
        "vision-quest",
    )
    for role in routine_haiku_roles:
        chain = approved_chain_for_role(role)
        assert chain, f"{role} must keep an approved provider chain"
        steps = {s.provider: s.model for s in failover_steps_for_providers(chain, role)}
        assert steps.get("claude") == "claude-haiku-5-5", f"{role} should use claude-haiku-5-5, got {steps}"

    for role in ("issue-remediator", "pr-remediator", "test-hygiene", "mad-scientist", "project-steward"):
        chain = approved_chain_for_role(role)
        assert chain, f"{role} must keep an approved provider chain"
        steps = {s.provider: s.model for s in failover_steps_for_providers(chain, role)}
        assert steps.get("claude") == "claude-sonnet-5-5", f"{role} should use claude-sonnet-5-5, got {steps}"

    # #4888: the reviewer chain and its Claude model are owner-approved; cost work must not touch them.
    assert approved_chain_for_role("code-reviewer") == ("antigravity", "claude", "codex", "cursor-agent")
    cr_steps = {
        s.provider: s.model
        for s in failover_steps_for_providers(approved_chain_for_role("code-reviewer"), "code-reviewer")
    }
    assert cr_steps.get("claude") == "claude-opus-5-5"

    for board_role in ("board-secretary", "chief-architect", "fleet-critic", "product-owner"):
        b_chain = approved_chain_for_role(board_role)
        assert b_chain
        b_steps = {s.provider: s.model for s in failover_steps_for_providers(b_chain, board_role)}
        assert b_steps.get("claude") == "claude-opus-5-5"


def test_enrich_skips_unchanged_roles() -> None:
    raw = {"name": "rd-barb", "title": "Barb", "providers": ["claude"]}
    assert enrich_role_provider_policy(raw) is raw


def test_enrich_skips_fake_provider_fixtures() -> None:
    raw = {"name": "night-watch", "title": "Night Watch", "providers": ["fake", "claude"]}
    assert enrich_role_provider_policy(raw) is raw
    bare = {"name": "pr-remediator", "title": "PR Remediator", "repos": ["UpstreamDrift"]}
    assert enrich_role_provider_policy(bare) is bare


def test_antigravity_unrestricted_by_default_and_honors_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import role_provider_chains as rpc

    assert not is_antigravity_restricted_repo("Gasification_Model")
    assert not is_antigravity_restricted_repo("Tools_Private")
    assert not is_antigravity_restricted_repo("Repository_Management")
    assert not is_antigravity_restricted_repo("work_private")
    assert not is_antigravity_restricted_repo("org/SBIR_Foo")
    assert not is_antigravity_restricted_repo("Runner_Dashboard")

    monkeypatch.setattr(rpc, "antigravity_restricted_repo_bases", lambda: frozenset({"CustomRestricted"}))
    assert is_antigravity_restricted_repo("org/CustomRestricted")
    assert not is_antigravity_restricted_repo("Gasification_Model")


def test_fleet_watch_chain_includes_antigravity_fallback() -> None:
    """#5004: codex quota + claude OAuth exhaustion left fleet-watch with no usable provider."""
    from staff.role_provider_chains import approved_chain_for_role

    chain = approved_chain_for_role("fleet-watch")
    assert chain is not None
    assert "antigravity" in chain, f"fleet-watch must reach antigravity, got {chain}"
    assert chain[0] == "codex", "fleet-watch keeps codex primary (#4689)"


@pytest.mark.parametrize("role", ["pm-affinedrift", "pm-gasification"])
def test_pm_persona_chains_include_antigravity_fallback(role: str) -> None:
    """#5066: claude/codex/cursor-agent quota exhaustion must still leave antigravity."""
    from staff.role_provider_chains import approved_chain_for_role

    chain = approved_chain_for_role(role)
    assert chain is not None
    assert chain == ("claude", "codex", "cursor-agent", "antigravity"), f"{role} fallback order, got {chain}"


def _legacy_fleet_watch_spec() -> object:
    """Repository_Management-style YAML: legacy triple, no explicit failover_chain."""
    return parse_role(
        enrich_role_provider_policy(
            {"name": "fleet-watch", "title": "Fleet Watch", "providers": ["codex", "claude", "cursor-agent"]}
        ),
        "fleet-watch.yml",
    )


def test_fleet_watch_resolves_antigravity_on_unrestricted_repo() -> None:
    """Non-restricted repo (``Tools``) must keep antigravity in the resolved chain."""
    resolved = resolve_failover_chain(_legacy_fleet_watch_spec(), repo="Tools")
    assert "antigravity" in [s.provider for s in resolved]


def test_fleet_watch_keeps_antigravity_on_private_repo() -> None:
    """#5028: private-repo restrictions are cleared so antigravity remains eligible."""
    resolved = resolve_failover_chain(_legacy_fleet_watch_spec(), repo="Repository_Management")
    assert "antigravity" in [s.provider for s in resolved]


def test_resolve_chain_keeps_antigravity_for_gasification_and_drops_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from staff import role_provider_chains as rpc

    role = parse_role(
        {
            "name": "research-scout",
            "title": "RS",
            "providers": ["codex", "claude", "antigravity"],
            "retry": {
                "failover_chain": [
                    {"provider": "codex", "model": "gpt-6.1-sol"},
                    {"provider": "claude", "model": "claude-opus-5-5"},
                    {"provider": "antigravity", "model": "gemini-4-hydrogen"},
                ]
            },
        },
        "research-scout.yml",
    )
    chain = resolve_failover_chain(role, repo="Gasification_Model")
    assert [s.provider for s in chain] == ["codex", "claude", "antigravity"]

    monkeypatch.setattr(rpc, "antigravity_restricted_repo_bases", lambda: frozenset({"Gasification_Model"}))
    filtered = resolve_failover_chain(role, repo="Gasification_Model")
    assert [s.provider for s in filtered] == ["codex", "claude"]


@pytest.mark.parametrize(
    ("branch", "provider"),
    [
        ("claude/fix-1", "claude"),
        ("codex/wp-9", "codex"),
        ("cursor/foo-87d5", "cursor-agent"),
        ("gemini/lane", "antigravity"),
        ("qwen-ct-1/4761-review", "qwen"),
        ("qwen/4689-unchanged-head-blocked", "qwen"),
        ("Qwen-og-rd-4750/sigterm", "qwen"),
        ("grok/4784-attribution", "grok"),
        ("grok-4.7-high-lane/x", "grok"),
    ],
)
def test_infer_author_from_branch_prefix(branch: str, provider: str) -> None:
    assert infer_author_provider_from_branch(branch) == provider


@pytest.mark.parametrize(
    "branch",
    [
        "fix-qwen-provider-4755",
        "qwen3.8-flash-experiment",
        "",
    ],
)
def test_non_lane_qwen_branches_are_not_inferred(branch: str) -> None:
    """Only a leading ``qwen-``/``qwen/`` lane prefix names a Qwen author (#4755)."""
    assert infer_author_provider_from_branch(branch) is None


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("pm-affinedrift", ("claude", "codex", "cursor-agent", "antigravity")),
        ("pm-gasification", ("claude", "codex", "cursor-agent", "antigravity")),
        ("pr-remediator", ("codex", "cursor-agent", "claude", "antigravity")),
    ],
)
def test_antigravity_is_last_resort_fallback_for_remediation_roles(role: str, expected: tuple[str, ...]) -> None:
    """#5066: quota-exhausted codex/claude lanes must reach antigravity last."""
    from staff.role_provider_chains import approved_chain_for_role

    chain = approved_chain_for_role(role)
    assert chain == expected, f"{role} chain changed: {chain}"
    assert chain[-1] == "antigravity", "antigravity must be a fallback, never promoted"


def test_pr_remediator_enrichment_resolves_antigravity_with_gemini_model() -> None:
    """#5066: RM-style legacy triple YAML picks up the new fallback on enrichment."""
    spec = parse_role(
        enrich_role_provider_policy(
            {"name": "pr-remediator", "title": "PR Remediator", "providers": ["codex", "cursor-agent", "claude"]}
        ),
        "pr-remediator.yml",
    )
    assert spec.valid, spec.errors
    resolved = resolve_failover_chain(spec, requested_provider="codex", repo="Runner_Dashboard")
    assert [s.provider for s in resolved] == ["codex", "cursor-agent", "claude", "antigravity"]
    assert resolved[-1].model == "gemini-4-hydrogen"


# --- #5085: code-reviewer chain must skip quota-cooled providers ----------------


def _code_reviewer_spec(
    providers: tuple[str, ...] = ("codex", "antigravity", "claude", "cursor-agent"),
) -> object:
    return parse_role(
        {
            "name": "code-reviewer",
            "title": "Code Reviewer",
            "providers": list(providers),
            "retry": {"failover_chain": [{"provider": p} for p in providers]},
        },
        "code-reviewer.yml",
    )


def test_prioritize_reviewer_providers_puts_usable_independent_reviewers_first() -> None:
    from staff.role_provider_chains import prioritize_reviewer_providers

    ordered = prioritize_reviewer_providers(
        ("codex", "antigravity", "claude", "cursor-agent"),
        is_cooling=lambda provider: provider == "claude",
    )
    assert ordered == ("antigravity", "codex", "cursor-agent", "claude")


def test_prioritize_reviewer_providers_keeps_policy_order_when_all_cool() -> None:
    from staff.role_provider_chains import prioritize_reviewer_providers

    chain = ("codex", "claude")
    assert prioritize_reviewer_providers(chain, is_cooling=lambda provider: True) == chain


def test_reviewer_selection_skips_quota_cooled_codex() -> None:
    from staff.provider_cooldown import mark_provider_cooldown
    from staff.review import select_reviewer_provider

    mark_provider_cooldown("codex", "quota_exhausted")
    sel = select_reviewer_provider(None, role_spec=_code_reviewer_spec(), repo="Runner_Dashboard")
    assert sel.provider != "codex"
    assert sel.provider in {"antigravity", "claude"}


def test_reviewer_selection_prefers_non_exhausted_claude_over_codex() -> None:
    from staff.provider_cooldown import mark_provider_cooldown
    from staff.review import select_reviewer_provider

    mark_provider_cooldown("antigravity", "quota_exhausted")
    sel = select_reviewer_provider(None, role_spec=_code_reviewer_spec(), repo="Runner_Dashboard")
    assert sel.provider == "claude"


def test_reviewer_selection_keeps_antigravity_restriction_when_codex_cools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from staff.provider_cooldown import mark_provider_cooldown
    from staff.review import select_reviewer_provider

    from staff import role_provider_chains as rpc

    monkeypatch.setattr(rpc, "antigravity_restricted_repo_bases", lambda: frozenset({"RestrictedRepo"}))
    mark_provider_cooldown("codex", "quota_exhausted")
    sel = select_reviewer_provider(None, role_spec=_code_reviewer_spec(), repo="org/RestrictedRepo")
    assert sel.provider == "claude"


def test_reviewer_selection_keeps_author_exclusion_when_codex_cools() -> None:
    from staff.provider_cooldown import mark_provider_cooldown
    from staff.review import select_reviewer_provider

    mark_provider_cooldown("codex", "quota_exhausted")
    sel = select_reviewer_provider("antigravity", role_spec=_code_reviewer_spec(), repo="Runner_Dashboard")
    assert sel.provider == "claude"
    assert sel.same_provider is False


def test_all_policy_roles_parse_cleanly() -> None:
    from staff.role_provider_chains import approved_chain_for_role

    for role in (
        "code-reviewer",
        "night-watch",
        "pr-remediator",
        "librarian",
        "research-scout",
    ):
        chain = approved_chain_for_role(role)
        assert chain
        spec = parse_role(
            enrich_role_provider_policy({"name": role, "title": role, "providers": list(chain)}),
            f"{role}.yml",
        )
        assert spec.valid, spec.errors
        resolved = resolve_failover_chain(spec, repo="Runner_Dashboard")
        assert resolved
        assert resolved[0] == FailoverStep(chain[0], resolved[0].model)
