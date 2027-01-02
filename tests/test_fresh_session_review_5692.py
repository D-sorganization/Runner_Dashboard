"""Fresh-session review rule (#5692, partial backport of RM#3515/RM#3516).

Only the authoring session and the pull author's posting account are excluded
from review in the merge guard. Provider family and model string no longer
disqualify. General-bot (hub relay) PASS counting is out of scope and stays
inert on the unknown-author path.
"""

from __future__ import annotations

import pytest

from shared_scripts.independent_exact_head_review import (
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
    IndependentHeadReview,
    author_sessions_from_commit_messages,
    contributors_from_commits,
    independent_review_hold_reason,
    non_author_pass_for_unknown_author,
    parse_issue_comments,
    review_sessions,
    verdict_is_independent,
)

pytestmark = pytest.mark.unit

_HEAD = "d" * 40
_TRAILERS = "Model: openai/gpt-6.1-sol\nAgent-Session: lane-author-1"


def _commit(message: str, login: str = "d-sorgcodexagent[bot]") -> dict:
    return {
        "sha": _HEAD,
        "author": {"login": login},
        "commit": {"message": message},
        "parents": [],
    }


def _comment(pass_model: str, extra: str = "", login: str = "d-sorgclaudeagent[bot]") -> dict:
    body = f"## {INDEPENDENT_REVIEW_MARKER} (seat / `{pass_model}`)\nVerdict: PASS @{_HEAD}\n{extra}\n"
    return {
        "body": body,
        "created_at": "2026-12-31T00:00:00Z",
        "user": {"login": login},
        "html_url": "https://example.invalid/c1",
    }


def _reviews(item: dict) -> list[IndependentHeadReview]:
    return parse_issue_comments([item])


def test_same_model_string_no_longer_disqualifies() -> None:
    rows = _reviews(_comment("gpt-6.1-sol"))
    assert verdict_is_independent(rows[0], "openai/gpt-6.1-sol") is True
    reasons = independent_review_hold_reason(rows, head_sha=_HEAD, author_model="openai/gpt-6.1-sol")
    assert reasons == []


def test_same_provider_family_login_no_longer_disqualifies() -> None:
    # Reviewer App authenticates openai; author model is also openai.
    rows = _reviews(_comment("some-other-model", login="d-sorgcodexagent[bot]"))
    assert verdict_is_independent(rows[0], "openai/gpt-6.1-sol") is True


def test_authoring_session_is_excluded() -> None:
    contributors = contributors_from_commits([_commit(_TRAILERS)], head_sha=_HEAD)
    assert contributors[0].session == "lane-author-1"
    rows = _reviews(_comment("claude-opus-4", extra="Reviewer session: LANE-AUTHOR-1"))
    assert verdict_is_independent(rows[0], "openai/gpt-6.1-sol", contributors=contributors) is False


@pytest.mark.parametrize(
    "line",
    [
        "Agent-Session: lane-author-1",
        "- **Session:** `lane-author-1`",
        "Claude-Session: lane-author-1",
    ],
)
def test_authoring_session_declaration_forms(line: str) -> None:
    contributors = contributors_from_commits([_commit(_TRAILERS)], head_sha=_HEAD)
    rows = _reviews(_comment("claude-opus-4", extra=line))
    assert verdict_is_independent(rows[0], "openai/gpt-6.1-sol", contributors=contributors) is False


def test_fenced_session_declaration_does_not_exclude() -> None:
    contributors = contributors_from_commits([_commit(_TRAILERS)], head_sha=_HEAD)
    rows = _reviews(_comment("claude-opus-4", extra="```\nReviewer session: lane-author-1\n```"))
    assert verdict_is_independent(rows[0], "openai/gpt-6.1-sol", contributors=contributors) is True


def test_pull_author_account_is_excluded() -> None:
    rows = _reviews(_comment("claude-opus-4", login="d-sorgcodexagent[bot]"))
    reasons = independent_review_hold_reason(
        rows,
        head_sha=_HEAD,
        author_model="openai/gpt-6.1-sol",
        author_login="d-sorgcodexagent[bot]",
    )
    assert reasons and "not counted" in reasons[0]


def test_fresh_session_with_no_session_line_counts() -> None:
    # RM#3516 limit: a review declaring no session is treated as fresh.
    contributors = contributors_from_commits([_commit(_TRAILERS)], head_sha=_HEAD)
    rows = _reviews(_comment("gpt-6.1-sol"))
    assert verdict_is_independent(rows[0], "openai/gpt-6.1-sol", contributors=contributors) is True


def test_claude_session_trailer_is_an_authoring_session() -> None:
    sessions = author_sessions_from_commit_messages(["Model: x\nClaude-Session: s-9"])
    assert sessions == frozenset({"s-9"})


def test_hub_relay_stays_inert_for_unknown_author() -> None:
    row = IndependentHeadReview(
        verdict="PASS",
        head_sha=_HEAD,
        reviewer_model="",
        created_at="2026-12-31T00:00:00Z",
        reviewer_login="d-sorggeneralagent[bot]",
    )
    assert non_author_pass_for_unknown_author(row, "someone[bot]") is False


def test_session_helpers_validate_types() -> None:
    with pytest.raises(TypeError):
        review_sessions(123)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        author_sessions_from_commit_messages("not-a-list")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        verdict_is_independent(
            IndependentHeadReview("PASS", _HEAD, "m", ""),
            123,  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError):
        verdict_is_independent("nope", "openai/gpt-6.1-sol")  # type: ignore[arg-type]


def test_session_alone_does_not_identify_commit_history() -> None:
    with pytest.raises(ValueError, match="neither an author login nor a model"):
        contributors_from_commits([_commit("Agent-Session: lane-author-1", login="")], head_sha=_HEAD)


def test_every_declared_authoring_session_is_collected() -> None:
    message = "Model: openai/gpt-6.1-sol\nAgent-Session: lane-a\nAgent-Session: lane-b"
    contributors = contributors_from_commits([_commit(message)], head_sha=_HEAD)
    assert {c.session for c in contributors} == {"lane-a", "lane-b"}
    rows = _reviews(_comment("claude-opus-4", extra="Reviewer session: lane-b"))
    assert verdict_is_independent(rows[0], "openai/gpt-6.1-sol", contributors=contributors) is False


def test_unidentified_reviewer_does_not_count() -> None:
    row = IndependentHeadReview(
        verdict="PASS",
        head_sha=_HEAD,
        reviewer_model="",
        created_at="2026-12-31T00:00:00Z",
        reviewer_login=RUNNER_DASHBOARD_BOT_LOGIN,
    )
    assert verdict_is_independent(row, "openai/gpt-6.1-sol") is False
