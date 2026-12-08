"""Tests for antigravity code-reviewer enablement and provider-agnostic fallback (#5028)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from staff.adapters import ProviderAdapter
from staff.failover_dispatch import resolve_provider_and_model
from staff.plan import RunRequest
from staff.provider_failover_config import FailoverStep
from staff.review import DEFAULT_REVIEWER_PROVIDERS, select_reviewer_provider
from staff.role_provider_chains import (
    approved_chain_for_role,
    provider_default_model,
    reset_role_provider_chains_cache,
)

from staff.roles import RoleSpec

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_cfg() -> None:
    reset_role_provider_chains_cache()


def _adapter(provider: str, *, installed: bool = True, default_model: str | None = None) -> MagicMock:
    defaults = {
        "antigravity": "gemini-4-hydrogen",
        "claude": "claude-opus-5-5",
        "codex": "gpt-6.1-sol",
        "cursor-agent": "grok-4.7-high",
    }
    return MagicMock(
        spec=ProviderAdapter,
        provider_id=provider,
        default_model=default_model or defaults.get(provider),
        models=(),
        unattended=True,
        installed=lambda: installed,
    )


def _code_reviewer_role() -> RoleSpec:
    return RoleSpec(
        name="code-reviewer",
        title="Code Reviewer",
        providers=("antigravity", "claude", "codex", "cursor-agent"),
        model="gemini-4-hydrogen",
        permissions={"code_read_only": True, "push_branch": False, "open_pr": False},
        failover_chain=(
            FailoverStep("antigravity", "gemini-4-neon"),
            FailoverStep("claude", "claude-opus-5-5"),
            FailoverStep("codex", "gpt-6.1-sol"),
            FailoverStep("cursor-agent", "grok-4.7-high"),
        ),
    )


def test_config_chain_and_models_updated() -> None:
    assert approved_chain_for_role("code-reviewer") == (
        "antigravity",
        "claude",
        "codex",
        "cursor-agent",
    )
    assert DEFAULT_REVIEWER_PROVIDERS == (
        "antigravity",
        "claude",
        "codex",
        "cursor-agent",
    )
    assert provider_default_model("antigravity") == "gemini-4-hydrogen"
    assert provider_default_model("cursor-agent") == "grok-4.7-high"


def test_antigravity_allowed_on_private_repos_and_excludes_self_author() -> None:
    for repo in ("Tools_Private", "Gasification_Model", "Repository_Management", "work_private"):
        sel_claude_pr = select_reviewer_provider("claude", repo=repo)
        assert sel_claude_pr.provider == "antigravity"
        assert sel_claude_pr.same_provider is False

        sel_agy_pr = select_reviewer_provider("antigravity", repo=repo)
        assert sel_agy_pr.provider == "claude"
        assert sel_agy_pr.same_provider is False


def test_failover_skips_paused_cooldown_and_quota_exhausted_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    import provider_switch as provider_switch_mod

    from staff import failover_dispatch

    role = _code_reviewer_role()
    adapters = {
        "antigravity": _adapter("antigravity"),
        "claude": _adapter("claude"),
        "codex": _adapter("codex"),
        "cursor-agent": _adapter("cursor-agent"),
    }
    monkeypatch.setattr(failover_dispatch, "_provider_auth_blocks", lambda p, m: False)
    monkeypatch.setattr(failover_dispatch.quota_mod, "ceiling_percent", lambda v: None)

    # antigravity paused, claude in cooldown -> falls back to codex
    monkeypatch.setattr(provider_switch_mod, "is_disabled", lambda p: p == "antigravity")
    monkeypatch.setattr(failover_dispatch, "provider_in_cooldown", lambda p: p == "claude")
    monkeypatch.setattr(failover_dispatch.quota_mod, "headroom", lambda p, c: (True, ""))

    pick = resolve_provider_and_model(
        adapters,
        "hub",
        RunRequest(role="code-reviewer", repo="Tools_Private", prompt="review"),
        role,
    )
    assert pick.provider == "codex"

    # antigravity paused, codex out of quota -> falls back to claude
    monkeypatch.setattr(failover_dispatch, "provider_in_cooldown", lambda p: False)
    monkeypatch.setattr(failover_dispatch.quota_mod, "headroom", lambda p, c: (p != "codex", ""))

    pick2 = resolve_provider_and_model(
        adapters,
        "hub",
        RunRequest(role="code-reviewer", repo="Tools_Private", prompt="review"),
        role,
    )
    assert pick2.provider == "claude"

    # explicit antigravity on Tools_Private succeeds (no 422 restriction)
    monkeypatch.setattr(provider_switch_mod, "is_disabled", lambda p: False)
    pick3 = resolve_provider_and_model(
        adapters,
        "hub",
        RunRequest(role="code-reviewer", provider="antigravity", repo="Tools_Private", prompt="review"),
        role,
    )
    assert pick3.provider == "antigravity"


def test_disabled_explicit_read_only_provider_skips_pr_author_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    import provider_switch as provider_switch_mod

    from staff import failover_dispatch, review

    role = _code_reviewer_role()
    adapters = {
        "antigravity": _adapter("antigravity"),
        "claude": _adapter("claude"),
        "codex": _adapter("codex"),
        "cursor-agent": _adapter("cursor-agent"),
    }
    monkeypatch.setattr(failover_dispatch, "_provider_auth_blocks", lambda p, m: False)
    monkeypatch.setattr(failover_dispatch, "provider_in_cooldown", lambda p: False)
    monkeypatch.setattr(failover_dispatch.quota_mod, "ceiling_percent", lambda v: None)
    monkeypatch.setattr(failover_dispatch.quota_mod, "headroom", lambda p, c: (True, ""))
    monkeypatch.setattr(provider_switch_mod, "is_disabled", lambda p: p == "antigravity")
    monkeypatch.setattr(review, "detect_author_provider", lambda **kwargs: "claude")

    pick = resolve_provider_and_model(
        adapters,
        "hub",
        RunRequest(
            role="code-reviewer",
            provider="antigravity",
            pr=5029,
            repo="Runner_Dashboard",
            head_ref="claude/some-branch",
            prompt="review",
        ),
        role,
    )
    assert pick.provider == "codex"
    assert pick.requested_provider == "antigravity"
    assert pick.substitution_reason == "code_read_only"
