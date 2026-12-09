"""WP7 (#5043): exact-head PASS quorum needs N=2 distinct model families."""

from __future__ import annotations

from datetime import UTC, datetime

from coordination.merge_shepherd_exact_head import HeadReviewPass, pass_at_head

from shared_scripts.independent_exact_head_review import (
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
    independent_pass_families,
    independent_review_hold_reason,
    model_family,
    parse_issue_comments,
)

_HEAD = "d" * 40
_AUTHOR = "codex-desk-001"  # openai family


def _comment(reviewer: str, *, login: str = RUNNER_DASHBOARD_BOT_LOGIN, stamp: str = "2026-12-08T10:00:00Z") -> dict:
    body = f"### {INDEPENDENT_REVIEW_MARKER} (`review` / `{reviewer}`) — Verdict: `PASS @{_HEAD}`\n"
    return {"body": body, "created_at": stamp, "user": {"login": login}}


def test_model_family_from_login_then_model_token() -> None:
    assert model_family("claude-sonnet-4-6") == "anthropic"
    assert model_family("gpt-5-codex") == "openai"
    assert model_family("qwen3.8-flash") == "alibaba"
    assert model_family("gemini-3-flash") == "google"
    # Authenticated App login outranks the self-declared model token.
    assert model_family("claude-sonnet-4-6", reviewer_login="d-sorggeminiagent[bot]") == "google"
    assert model_family("") == ""


def test_two_passes_same_family_do_not_reach_quorum() -> None:
    reviews = parse_issue_comments([_comment("claude-sonnet-4-6"), _comment("claude-opus-4-6")])
    assert independent_pass_families(reviews, head_sha=_HEAD, author_model=_AUTHOR) == frozenset({"anthropic"})
    reasons = independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR)
    assert reasons and "quorum" in reasons[0]


def test_two_passes_distinct_families_clear_quorum() -> None:
    reviews = parse_issue_comments([_comment("claude-sonnet-4-6"), _comment("gemini-3-flash")])
    assert independent_pass_families(reviews, head_sha=_HEAD, author_model=_AUTHOR) == frozenset(
        {"anthropic", "google"}
    )
    assert independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR) == []


def test_single_pass_does_not_clear_and_same_model_pass_is_ineligible() -> None:
    reviews = parse_issue_comments([_comment("claude-sonnet-4-6")])
    assert independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR)
    # Same model string as the author is ineligible (#4249), so it adds no family.
    reviews = parse_issue_comments([_comment(_AUTHOR), _comment("claude-sonnet-4-6")])
    assert independent_pass_families(reviews, head_sha=_HEAD, author_model=_AUTHOR) == frozenset({"anthropic"})


def _pass(model: str, stamp: str = "2026-12-08T10:00:00Z") -> HeadReviewPass:
    return HeadReviewPass(pr=7, head_sha=_HEAD, verdict="approve", recorded_at=stamp, reviewer_model=model)


def test_shepherd_pass_at_head_requires_two_families() -> None:
    now = datetime(2026, 12, 8, 12, tzinfo=UTC)
    # Legacy default: a single fresh pass governs (base-policy consumers unchanged).
    assert pass_at_head((_pass("claude-sonnet-4-6"),), pr=7, head_sha=_HEAD, now=now) == (
        True,
        "exact_head_pass",
    )
    # WP7 opt-in (the review-arm armer passes MIN_PASS_FAMILIES=2): one family is not a quorum.
    assert pass_at_head((_pass("claude-sonnet-4-6"),), pr=7, head_sha=_HEAD, now=now, min_pass_families=2) == (
        False,
        "quorum_not_met",
    )
    assert pass_at_head(
        (_pass("claude-sonnet-4-6"), _pass("claude-opus-4-6")),
        pr=7,
        head_sha=_HEAD,
        now=now,
        min_pass_families=2,
    ) == (False, "quorum_not_met")
    ok, detail = pass_at_head(
        (_pass("claude-sonnet-4-6"), _pass("gemini-3-flash")),
        pr=7,
        head_sha=_HEAD,
        now=now,
        min_pass_families=2,
    )
    assert (ok, detail) == (True, "exact_head_pass")
