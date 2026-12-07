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
    assert [s["provider"] for s in chain] == ["antigravity", "claude", "codex"]
    assert enriched["providers"] == ["antigravity", "claude", "codex"]


def test_routine_roles_avoid_opus_and_codex_first_and_exclude_subq() -> None:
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
        assert chain and chain[0] != "codex", f"{role} should not lead with quota-blocked codex"
        steps = {s.provider: s.model for s in failover_steps_for_providers(chain, role)}
        assert steps.get("claude") == "claude-haiku-5-5", f"{role} should use claude-haiku-5-5, got {steps}"

    cr_chain = approved_chain_for_role("code-reviewer")
    assert cr_chain and cr_chain[0] != "codex"
    cr_steps = {s.provider: s.model for s in failover_steps_for_providers(cr_chain, "code-reviewer")}
    assert cr_steps.get("claude") == "claude-sonnet-5-5"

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


def test_antigravity_denied_on_restricted_repos() -> None:
    assert is_antigravity_restricted_repo("Gasification_Model")
    assert is_antigravity_restricted_repo("org/SBIR_Foo")
    assert not is_antigravity_restricted_repo("Runner_Dashboard")


def test_resolve_chain_drops_antigravity_for_gasification() -> None:
    role = parse_role(
        {
            "name": "research-scout",
            "title": "RS",
            "providers": ["codex", "claude", "antigravity"],
            "retry": {
                "failover_chain": [
                    {"provider": "codex", "model": "gpt-6.1-sol"},
                    {"provider": "claude", "model": "claude-opus-5-5"},
                    {"provider": "antigravity", "model": "gemini-3.8-flash-high"},
                ]
            },
        },
        "research-scout.yml",
    )
    chain = resolve_failover_chain(role, repo="Gasification_Model")
    assert [s.provider for s in chain] == ["codex", "claude"]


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
