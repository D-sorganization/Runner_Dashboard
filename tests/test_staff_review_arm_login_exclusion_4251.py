"""review-arm must not dispatch the provider that minted the head commit (#4251).

RD has no Qwen App identity, so a Qwen CLI lane commits as ``d-sorgcodexagent[bot]``.
``detect_author_provider`` resolves that head to the ``qwen`` family from its
``Agent-Id`` trailer, and ``decide`` then offered ``codex`` as the independent
reviewer — the same provider whose bot authored the commit object. The reviewer
role's own rule ("Never review a diff written by the provider running the review")
forces an escalate, so every round was doomed and the PR hit ``round_cap``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from staff.review_arm.policy import Candidate, decide

HEAD = "b" * 40


def candidate(**kwargs: Any) -> Candidate:
    return replace(
        Candidate(
            "Runner_Dashboard",
            4777,
            HEAD,
            author_provider="qwen",
            checks_green=True,
            checks_head=HEAD,
            holds_available=True,
        ),
        **kwargs,
    )


def test_qwen_head_minted_by_the_codex_bot_reviews_with_claude() -> None:
    """The live PR #4777 shape: Agent-Id qwen-*, commit author d-sorgcodexagent[bot]."""
    decision = decide(candidate(author_login="d-sorgcodexagent[bot]"))
    assert decision.action == "review"
    assert decision.reason == "independent_reviewer"
    assert decision.provider == "claude"


def test_missing_login_keeps_the_family_only_selection() -> None:
    assert decide(candidate()).provider == "codex"
    assert decide(candidate(author_login="")).provider == "codex"


@pytest.mark.parametrize(
    ("login", "expected"),
    [
        ("d-sorgcodexagent[bot]", "claude"),
        ("d-sorgclaudeagent[bot]", "codex"),
        ("d-sorggeminiagent[bot]", "codex"),
        ("d-sorgagyagent[bot]", "codex"),
        ("D-SORGCODEXAGENT[BOT]", "claude"),
    ],
)
def test_the_minting_bots_provider_is_never_the_reviewer(login: str, expected: str) -> None:
    assert decide(candidate(author_login=login)).provider == expected


@pytest.mark.parametrize("login", ["", "dieterolson", "d-sorggeneralagent[bot]", "dependabot[bot]"])
def test_a_login_that_is_not_a_reviewer_provider_changes_nothing(login: str) -> None:
    """The shared fleet bot and human logins carry no codex/claude provenance to exclude."""
    assert decide(candidate(author_login=login)).provider == "codex"


def test_a_pool_left_with_only_the_minting_provider_fails_closed() -> None:
    decision = decide(candidate(author_login="d-sorgcodexagent[bot]", providers=("codex",)))
    assert (decision.action, decision.reason, decision.provider) == (
        "escalate",
        "no_independent_reviewer",
        "",
    )


def test_real_codex_author_still_routes_to_claude() -> None:
    """Unchanged by this fix: the author's own family was already excluded."""
    assert decide(candidate(author_provider="codex", author_login="d-sorgcodexagent[bot]")).provider == "claude"


def test_claude_author_minted_by_the_codex_bot_fails_closed() -> None:
    """Both reviewers are discredited, so escalate instead of burning a doomed round."""
    decision = decide(candidate(author_provider="claude", author_login="d-sorgcodexagent[bot]"))
    assert (decision.action, decision.reason) == ("escalate", "no_independent_reviewer")


def test_untouched_reject_precedence() -> None:
    assert decide(candidate(author_login="d-sorgcodexagent[bot]", blocked=True)).reason == "blocked_head"
    assert decide(candidate(author_login="d-sorgcodexagent[bot]", approved=True)).action == "arm"
    assert decide(candidate(author_login="d-sorgcodexagent[bot]", prior_runs=4)).reason == "round_cap"
