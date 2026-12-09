"""Defect-only review prompts and primary reviewer routing (#4888 slice 1, th_eec9aa9e4b40).

Primary reviewers: Codex ``gpt-6.1-sol``, Gemini ``gemini-4-neon`` (antigravity) and
Claude ``claude-opus-5-5``. Grok 4.7 (reached through cursor-agent) is backup-only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from staff.provider_failover_config import FailoverStep, resolve_failover_chain
from staff.review import (
    DEFAULT_REVIEWER_PROVIDERS,
    DEFECT_ONLY_REVIEW_POLICY,
    prepare_review_params,
    select_reviewer_provider,
)
from staff.role_provider_chains import (
    approved_chain_for_role,
    enrich_role_provider_policy,
    reset_role_provider_chains_cache,
)
from staff.role_spec import parse_role

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUNDLED_ROLE = _REPO_ROOT / "staff" / "roles" / "code-reviewer.yml"
# The Repository_Management copy of the role still lists the legacy triple.
_RM_LEGACY_ROLE = {"name": "code-reviewer", "title": "CR", "providers": ["codex", "cursor-agent", "claude"]}

EXPECTED_CHAIN = (
    FailoverStep("antigravity", "gemini-4-neon"),
    FailoverStep("claude", "claude-opus-5-5"),
    FailoverStep("codex", "gpt-6.1-sol"),
    FailoverStep("cursor-agent", "grok-4.7-high"),
)


@pytest.fixture(autouse=True)
def _reset_cfg() -> None:
    reset_role_provider_chains_cache()


def _rm_reviewer_spec():
    spec = parse_role(enrich_role_provider_policy(dict(_RM_LEGACY_ROLE)), "code-reviewer.yml")
    assert spec.valid, spec.errors
    return spec


def test_rm_reviewer_role_enriches_to_primary_trio_with_grok_backup() -> None:
    assert resolve_failover_chain(_rm_reviewer_spec(), repo="Runner_Dashboard") == EXPECTED_CHAIN


def test_review_model_overrides_do_not_leak_into_other_roles() -> None:
    night_watch = {"name": "night-watch", "title": "NW", "providers": ["codex", "cursor-agent", "claude"]}
    enriched = enrich_role_provider_policy(night_watch)
    models = {s["provider"]: s.get("model") for s in enriched["retry"]["failover_chain"]}
    assert models.get("claude") == "claude-haiku-5-5"

    # ``claude`` is in both chains: each role must keep its own override, never the other's.
    reviewer = {
        "name": "code-reviewer",
        "title": "CR",
        "providers": ["antigravity", "claude", "codex", "cursor-agent"],
    }
    reviewer_models = {
        s["provider"]: s.get("model") for s in enrich_role_provider_policy(reviewer)["retry"]["failover_chain"]
    }
    assert reviewer_models.get("claude") == "claude-opus-5-5"
    assert reviewer_models.get("claude") != models.get("claude")


@pytest.mark.parametrize(
    ("author", "provider", "model"),
    [
        ("codex", "antigravity", "gemini-4-neon"),
        ("claude", "antigravity", "gemini-4-neon"),
        ("antigravity", "claude", "claude-opus-5-5"),
        ("grok", "antigravity", "gemini-4-neon"),
        (None, "antigravity", "gemini-4-neon"),
    ],
)
def test_primary_reviewer_never_grok_while_primary_available(author: str | None, provider: str, model: str) -> None:
    spec = _rm_reviewer_spec()
    sel = select_reviewer_provider(author, list(spec.providers), role_spec=spec)
    assert (sel.provider, sel.model, sel.same_provider) == (provider, model, False)


def test_grok_reviews_only_when_every_primary_is_unhealthy() -> None:
    spec = _rm_reviewer_spec()
    sel = select_reviewer_provider("codex", ["codex", "cursor-agent"], role_spec=spec)
    assert (sel.provider, sel.model) == ("cursor-agent", "grok-4.7-high")


def test_default_reviewer_providers_match_approved_chain() -> None:
    assert approved_chain_for_role("code-reviewer") == DEFAULT_REVIEWER_PROVIDERS
    assert DEFAULT_REVIEWER_PROVIDERS[-1] == "cursor-agent"


def test_bundled_reviewer_role_matches_config_chain() -> None:
    data = yaml.safe_load(_BUNDLED_ROLE.read_text(encoding="utf-8"))
    spec = parse_role(data, "code-reviewer.yml")
    assert spec.valid, spec.errors
    assert tuple(spec.providers) == DEFAULT_REVIEWER_PROVIDERS
    assert resolve_failover_chain(spec, repo="Runner_Dashboard") == EXPECTED_CHAIN


_POLICY_PHRASES = (
    "high-severity",
    "medium",
    "security",
    "auth",
    "ci",
    "merge gates",
    "physics",
    "conservation",
    "migrations",
    "style",
    "naming",
    "nits",
    "file:line",
    "failure scenario",
)


@pytest.mark.parametrize("phrase", _POLICY_PHRASES)
def test_dispatch_prompt_is_defect_only(phrase: str) -> None:
    params = prepare_review_params({"repo": "Runner_Dashboard", "pr": 7, "provider": "codex"})
    assert DEFECT_ONLY_REVIEW_POLICY in params["prompt"]
    assert phrase in params["prompt"].lower()


@pytest.mark.parametrize("phrase", _POLICY_PHRASES)
def test_bundled_role_instructions_are_defect_only(phrase: str) -> None:
    data = yaml.safe_load(_BUNDLED_ROLE.read_text(encoding="utf-8"))
    assert phrase in str(data["instructions"]).lower()


def test_dispatch_prompt_keeps_verdict_contract() -> None:
    prompt = prepare_review_params({"repo": "Runner_Dashboard", "pr": 7, "provider": "codex"})["prompt"]
    assert "STAFF_RESULT: review approve|changes|escalate #7 @<head_sha7>" in prompt


@pytest.mark.parametrize("repo", ["Gasification_Model", "D-sorganization/SBIR_Phase2"])
def test_restricted_repo_never_routes_review_to_antigravity(repo: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gemini/antigravity must not see configured restricted repos."""
    from staff import role_provider_chains as rpc

    monkeypatch.setattr(
        rpc, "antigravity_restricted_repo_bases", lambda: frozenset({"Gasification_Model", "SBIR_Phase2"})
    )
    spec = _rm_reviewer_spec()
    sel = select_reviewer_provider("codex", list(spec.providers), role_spec=spec, repo=repo)
    assert (sel.provider, sel.model) == ("claude", "claude-opus-5-5")
    bare = select_reviewer_provider("codex", list(DEFAULT_REVIEWER_PROVIDERS), repo=repo)
    assert bare.provider == "claude"


def test_prepare_review_params_honours_restricted_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    import staff.review as review
    from staff import role_provider_chains as rpc

    monkeypatch.setattr(rpc, "antigravity_restricted_repo_bases", lambda: frozenset({"Gasification_Model"}))
    monkeypatch.setattr(review, "detect_author_provider", lambda **_: "codex")
    monkeypatch.setattr(review, "_fail_fast_unhealthy_providers", lambda c: (c, []))
    roster = {"code-reviewer": _rm_reviewer_spec()}
    params = prepare_review_params({"repo": "Gasification_Model", "pr": 3}, roster=roster)
    assert params["provider"] == "claude"


@pytest.mark.parametrize("healthy", [["antigravity"], None])
def test_restricted_repo_fails_closed_when_only_antigravity_remains(
    healthy: list[str] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from staff import role_provider_chains as rpc

    monkeypatch.setattr(rpc, "antigravity_restricted_repo_bases", lambda: frozenset({"Gasification_Model"}))
    sel = select_reviewer_provider("codex", healthy, repo="Gasification_Model")
    assert sel.provider != "antigravity"
