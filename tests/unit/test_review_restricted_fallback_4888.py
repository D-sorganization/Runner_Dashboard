"""Restricted-repo reviewer fallback must not launder a same-family review (#4888).

When Gemini/antigravity is unavailable for a restricted repo, selection falls back to
Claude. If the PR author is Claude, that fallback is a same-provider review and must be
flagged and downgraded to an alternate model, exactly like the other fallback paths.
"""

from __future__ import annotations

import pytest
from staff.review import (
    ALTERNATE_MODELS,
    is_same_provider_review,
    prepare_review_params,
    select_reviewer_provider,
)

pytestmark = pytest.mark.unit

RESTRICTED_REPO = "Gasification_Model"


@pytest.fixture(autouse=True)
def _configure_restricted_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import role_provider_chains as rpc

    monkeypatch.setattr(rpc, "antigravity_restricted_repo_bases", lambda: frozenset({RESTRICTED_REPO}))


def test_claude_author_fallback_is_flagged_same_provider() -> None:
    """The only candidate is restricted, so the Claude fallback must not read as independent."""
    sel = select_reviewer_provider("claude", ["antigravity"], repo=RESTRICTED_REPO)
    assert sel.provider == "claude"
    assert sel.same_provider is True
    assert sel.model == ALTERNATE_MODELS["claude"]


def test_cross_family_fallback_stays_independent() -> None:
    sel = select_reviewer_provider("codex", ["antigravity"], repo=RESTRICTED_REPO)
    assert (sel.provider, sel.same_provider, sel.model) == ("claude", False, None)


def test_unknown_author_fallback_stays_independent() -> None:
    sel = select_reviewer_provider(None, ["antigravity"], repo=RESTRICTED_REPO)
    assert (sel.provider, sel.same_provider) == ("claude", False)


def test_prepare_review_params_tags_same_provider_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fail-open surfaced in the prompt: a missing SAME_PROVIDER_TAG reads as independent."""
    import staff.review as review

    monkeypatch.setattr(review, "detect_author_provider", lambda **_: "claude")
    monkeypatch.setattr(review, "_fail_fast_unhealthy_providers", lambda candidates: (["antigravity"], []))
    params = prepare_review_params({"repo": RESTRICTED_REPO, "pr": 9})
    assert params["provider"] == "claude"
    assert params["model"] == ALTERNATE_MODELS["claude"]
    assert is_same_provider_review(params["prompt"])
