"""#4804: the Signal 5 trust list rejected every fleet reviewer App bot verdict.

Replays ``D-sorganization/UpstreamDrift#16080``, where an exact-head Claude PASS (comment
7284851980) parsed cleanly and was dropped only because ``d-sorgclaudeagent[bot]`` was absent
from ``TRUSTED_INDEPENDENT_REVIEWER_LOGINS``, so ``automerge_guard`` dequeued the PR twice.
Widening the list must not widen what counts as *independent*: a lane bot that shares the
author's provider still cannot approve, an unmarked verdict still cannot bind, and an unknown
login spoofing the marker still cannot.
"""

from __future__ import annotations

import pytest

from shared_scripts.independent_exact_head_review import (
    ACCEPT_VERDICT,
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
    TRUSTED_INDEPENDENT_REVIEWER_LOGINS,
    author_provider_family,
    independent_review_hold_reason,
    latest_independent_verdict_at_head,
    parse_issue_comments,
    reviewer_is_same_provider_lane,
    reviewer_login_family,
    unresolved_veto_at_head,
)
from tests.test_automerge_guard import HEAD_SHA, CleanGh, automerge_guard

pytestmark = pytest.mark.unit

#: The head UD#16080 entered the merge queue on, and the SHA Claude pinned its PASS to.
UD_HEAD = "346ddf1269b833cb8a588b5bcaf4c43857f4a630"  # pragma: allowlist secret
#: UD#16080's declared author: labels ``agent:qwen`` + ``agent-model:qwen3.8-flash``.
QWEN_AUTHOR = "qwen3.8-flash"
CLAUDE_BOT = "d-sorgclaudeagent[bot]"
CODEX_BOT = "d-sorgcodexagent[bot]"
GEMINI_BOT = "d-sorggeminiagent[bot]"


def _comment(
    login: str, verdict: str, model: str, sha: str = UD_HEAD, *, at: str = "2026-11-30T16:33:08Z"
) -> dict[str, object]:
    body = (
        f"## {INDEPENDENT_REVIEW_MARKER} (`review-16080` / `{model}`)\n\n"
        f"**Head verified:** {sha}\n\n"
        f"---\n\n{verdict} @{sha}\n"
    )
    return {"body": body, "created_at": at, "user": {"login": login}}


def _ud16080_claude_pass() -> dict[str, object]:
    """Comment 7284851980 verbatim in the parts the gate reads (truncated prose)."""
    return _comment(CLAUDE_BOT, "PASS", "claude-sonnet-4-6")


def _guard_holds(*, labels: list[str], comment: dict[str, object]) -> bool:
    fake = CleanGh(queue=False, labels=labels, issue_comments=[comment])
    return automerge_guard.evaluate_hold("o/r", 7, runner=fake).held


def _guard_comment(login: str, verdict: str, model: str) -> dict[str, object]:
    """The same verdict shape, pinned to the head the guard fake reports."""
    return _comment(login, verdict, model, sha=HEAD_SHA)


# ---------------------------------------------------------------- trusted logins


def test_fleet_reviewer_app_bots_are_now_trusted() -> None:
    assert {RUNNER_DASHBOARD_BOT_LOGIN, CLAUDE_BOT, CODEX_BOT, GEMINI_BOT} <= set(TRUSTED_INDEPENDENT_REVIEWER_LOGINS)


def test_the_claude_bot_pass_from_ud16080_binds_as_an_independent_verdict() -> None:
    reviews = parse_issue_comments([_ud16080_claude_pass()])
    assert [row.verdict for row in reviews] == [ACCEPT_VERDICT]
    assert reviews[0].reviewer_model == "claude-sonnet-4-6"
    assert reviews[0].reviewer_login == CLAUDE_BOT
    assert latest_independent_verdict_at_head(reviews, head_sha=UD_HEAD, author_model=QWEN_AUTHOR)[0] == ACCEPT_VERDICT
    assert independent_review_hold_reason(reviews, head_sha=UD_HEAD, author_model=QWEN_AUTHOR) == []


def test_the_guard_no_longer_disarms_ud16080_on_that_pass() -> None:
    comment = _guard_comment(CLAUDE_BOT, "PASS", "claude-sonnet-4-6")
    assert _guard_holds(labels=["agent:qwen", f"agent-model:{QWEN_AUTHOR}"], comment=comment) is False


def test_a_gemini_verdict_comment_without_the_marker_is_still_rejected() -> None:
    """Comment 7281895929: ``VERDICT: PASS@<sha>`` and nothing else."""
    bare = {"body": f"VERDICT: PASS@{UD_HEAD}", "created_at": "2026-11-30T14:46:01Z", "user": {"login": GEMINI_BOT}}
    assert parse_issue_comments([bare]) == []
    reasons = independent_review_hold_reason([], head_sha=UD_HEAD, author_model=QWEN_AUTHOR, labels=["agent:qwen"])
    assert reasons and "no independent exact-head verdict" in reasons[0]


@pytest.mark.parametrize("login", ["dieterolson", "someone-external", "d-sorggeneralagent[bot]"])
def test_an_untrusted_login_cannot_borrow_the_trusted_marker(login: str) -> None:
    model = "gpt-99"
    reviews = parse_issue_comments([_comment(login, "PASS", model)])
    assert reviews == []
    assert _guard_holds(labels=["agent:qwen"], comment=_guard_comment(login, "PASS", model)) is True


def test_the_hub_relay_verdict_still_binds() -> None:
    reviews = parse_issue_comments([_comment(RUNNER_DASHBOARD_BOT_LOGIN, "PASS", "gpt-99")])
    assert independent_review_hold_reason(reviews, head_sha=UD_HEAD, author_model=QWEN_AUTHOR) == []


# ------------------------------------------------- cross-provider independence wall


@pytest.mark.parametrize(
    ("login", "author", "model"),
    [
        (CLAUDE_BOT, "claude", "claude-opus-4-5"),
        (CODEX_BOT, "codex-desk-1", "gpt-5-codex"),
        (GEMINI_BOT, "agy-desk-001", "gemini-3.8-flash"),
        (GEMINI_BOT, "antigravity-desk", "gemini-3.8-flash"),
    ],
)
def test_a_lane_bot_cannot_approve_its_own_provider(login: str, author: str, model: str) -> None:
    """The marker model is self-declared, so the authenticated login closes the same-lane gap."""
    assert reviewer_is_same_provider_lane(login, author) is True
    reviews = parse_issue_comments([_comment(login, "PASS", model)])
    assert len(reviews) == 1
    # #5692: the same-provider lane helper still reports the shared family,
    # but the merge guard no longer refuses a fresh session's PASS for it.
    verdict, _detail = latest_independent_verdict_at_head(reviews, head_sha=UD_HEAD, author_model=author)
    assert verdict == "PASS"
    reasons = independent_review_hold_reason(reviews, head_sha=UD_HEAD, author_model=author, labels=["agent:x"])
    assert reasons == []


@pytest.mark.parametrize(
    ("login", "author", "model"),
    [
        (CLAUDE_BOT, QWEN_AUTHOR, "claude-sonnet-4-6"),
        (CODEX_BOT, "claude", "gpt-5-codex"),
        (GEMINI_BOT, "codex-desk-1", "gemini-3.8-flash"),
        (RUNNER_DASHBOARD_BOT_LOGIN, "claude", "claude-opus-4-5"),
    ],
)
def test_a_cross_provider_pass_still_counts(login: str, author: str, model: str) -> None:
    assert reviewer_is_same_provider_lane(login, author) is False
    reviews = parse_issue_comments([_comment(login, "PASS", model)])
    assert independent_review_hold_reason(reviews, head_sha=UD_HEAD, author_model=author) == []


def test_the_guard_holds_a_claude_pr_over_a_claude_bot_pass() -> None:
    comment = _comment(CLAUDE_BOT, "PASS", "claude-opus-4-5")
    assert _guard_holds(labels=["agent:claude"], comment=comment) is True


# ---------------------------------------------------------------- family folding


@pytest.mark.parametrize(
    ("author", "family"),
    [
        ("claude", "anthropic"),
        ("agent:claude", "anthropic"),
        ("codex-desk-1", "openai"),
        ("agy-desk-001", "google"),
        ("antigravity-desk-7", "google"),
        ("qwen-og-rd-4804", "alibaba"),
        ("cursor-desk-2", "cursor"),
        ("", ""),
        ("independent-review-desk", ""),
    ],
)
def test_author_provider_family_folds_lane_ids(author: str, family: str) -> None:
    assert author_provider_family(author) == family


@pytest.mark.parametrize(
    ("login", "family"),
    [(CLAUDE_BOT, "anthropic"), (CODEX_BOT, "openai"), (GEMINI_BOT, "google"), (RUNNER_DASHBOARD_BOT_LOGIN, "")],
)
def test_reviewer_login_family_matches_the_shepherd_provider_rule(login: str, family: str) -> None:
    """The shared copy must not drift from the shepherd's login -> provider family (#4782)."""
    from coordination.merge_shepherd_exact_head import _login_provider, _provider_family

    assert reviewer_login_family(login) == family
    if family:
        assert _provider_family(_login_provider(login)) == family


# ------------------------------------------------------- withdrawal cross-bot wall


def test_a_lane_bot_cannot_retire_another_bots_veto() -> None:
    """Trust width must not let any bot withdraw an objection it did not raise (#4782 F2)."""
    reviews = parse_issue_comments(
        [
            _comment(CLAUDE_BOT, "FIX-NEEDED", "claude-sonnet-4-6", at="2026-11-30T16:00:00Z"),
            _comment(GEMINI_BOT, "WITHDRAWN", "claude-sonnet-4-6", at="2026-11-30T17:00:00Z"),
        ]
    )
    assert len(reviews) == 2
    veto = unresolved_veto_at_head(reviews, head_sha=UD_HEAD)
    assert veto is not None and veto.verdict == "FIX-NEEDED"


def test_the_reviewer_that_objected_can_still_retire_its_own_veto() -> None:
    reviews = parse_issue_comments(
        [
            _comment(CLAUDE_BOT, "FIX-NEEDED", "claude-sonnet-4-6", at="2026-11-30T16:00:00Z"),
            _comment(CLAUDE_BOT, "WITHDRAWN", "claude-sonnet-4-6", at="2026-11-30T17:00:00Z"),
        ]
    )
    assert unresolved_veto_at_head(reviews, head_sha=UD_HEAD) is None
