"""An explicit ``provider: antigravity`` must not reach a Gemini-restricted repo (#4888).

Slice 1 (#4889) filtered antigravity out of reviewer *selection* for restricted
repos (Gasification_Model, SBIR*), but a caller-supplied ``provider`` skipped
selection entirely, so ``{"provider": "antigravity"}`` still routed the review of
a restricted repo to Gemini. The explicit override is now dropped for those repos
and the reviewer is re-selected; other repos and other providers are unchanged.
"""

from __future__ import annotations

import logging

import pytest
import staff.review as review
from staff.review import prepare_review_params
from staff.role_provider_chains import enrich_role_provider_policy, reset_role_provider_chains_cache
from staff.role_spec import parse_role

pytestmark = pytest.mark.unit

_RM_LEGACY_ROLE = {"name": "code-reviewer", "title": "CR", "providers": ["codex", "cursor-agent", "claude"]}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import role_provider_chains as rpc

    reset_role_provider_chains_cache()
    monkeypatch.setattr(review, "detect_author_provider", lambda **_: "codex")
    monkeypatch.setattr(review, "_fail_fast_unhealthy_providers", lambda c: (c, []))
    monkeypatch.setattr(
        rpc,
        "antigravity_restricted_repo_bases",
        lambda: frozenset({"Gasification_Model", "SBIR_Phase2", "sbir-notes"}),
    )


def _roster() -> dict[str, object]:
    spec = parse_role(enrich_role_provider_policy(dict(_RM_LEGACY_ROLE)), "code-reviewer.yml")
    assert spec.valid, spec.errors
    return {"code-reviewer": spec}


@pytest.mark.parametrize("repo", ["Gasification_Model", "D-sorganization/SBIR_Phase2", "sbir-notes"])
def test_explicit_antigravity_is_dropped_for_restricted_repos(repo: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=review.log.name):
        params = prepare_review_params(
            {"repo": repo, "pr": 3, "provider": "antigravity", "model": "gemini-4-neon"}, roster=_roster()
        )
    assert params["provider"] == "claude"
    assert "gemini" not in str(params.get("model") or "")
    assert params["rejected_provider"] == "antigravity"
    assert "restricted" in caplog.text


def test_explicit_antigravity_is_rejected_case_insensitively() -> None:
    params = prepare_review_params(
        {"repo": "Gasification_Model", "pr": 3, "provider": " Antigravity "}, roster=_roster()
    )
    assert params["provider"] == "claude"


def test_explicit_antigravity_is_kept_for_unrestricted_repos() -> None:
    params = prepare_review_params({"repo": "Runner_Dashboard", "pr": 3, "provider": "antigravity"}, roster=_roster())
    assert params["provider"] == "antigravity"
    assert "rejected_provider" not in params


@pytest.mark.parametrize("provider", ["codex", "claude", "cursor-agent"])
def test_other_explicit_providers_are_kept_for_restricted_repos(provider: str) -> None:
    params = prepare_review_params({"repo": "Gasification_Model", "pr": 3, "provider": provider}, roster=_roster())
    assert params["provider"] == provider
    assert "rejected_provider" not in params
