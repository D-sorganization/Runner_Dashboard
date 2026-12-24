"""#5332: a provider-qualified (slash-bearing) reviewer model id must still bind a PASS.

Replays ``D-sorganization/Repository_Management`` PR 3307 at head
``db94b64f760dbe902224c9d38729b02f02a0046b``. Its cross-family exact-head approvals (Gemini review
6473809597, Claude review 6491594351) were invisible to the Signal 5 guard because
``_REVIEWER_MODEL`` refused a slash inside the model token, so the head read as unreviewed and the
PR was ejected from the merge queue twice. The independence refusals below are the reason the fix
is limited to a backtick-quoted token.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from shared_scripts import independent_exact_head_review as guard

pytestmark = pytest.mark.unit

MARKER = guard.INDEPENDENT_REVIEW_MARKER
HEAD = "db94b64f760dbe902224c9d38729b02f02a0046b"  # pragma: allowlist secret
STALE_HEAD = "9c3f5a1e7b0d2486a1f9c3d0e5b7a219d4c6f8e0"  # pragma: allowlist secret
SLASH_MODEL = "agy/gemini-4-neon-high"
GEMINI_BOT = "d-sorggeminiagent[bot]"
HUB_BOT = "d-sorg-runner-dashboard[bot]"
OUTSIDER = "random-contributor"
SEAT = "`agy-lane-3833`"
STAMP = "2026-12-23T05:32:16Z"
CROSS_FAMILY_AUTHOR = "qwen3.8-flash"


def _body(model_slot: str, *, verdict: str = "PASS", sha: str = HEAD) -> str:
    """One marker block, as a reviewer lane publishes it (#4813 relay shape)."""
    return f"### {MARKER} ({SEAT} / {model_slot}) — Verdict: `{verdict} @{sha}`\n"


def _comment(body: str, login: str = GEMINI_BOT) -> dict[str, Any]:
    return {"body": body, "created_at": STAMP, "user": {"login": login}, "html_url": "https://x/c"}


def _approved(body: str, login: str = GEMINI_BOT, *, sha: str = HEAD) -> dict[str, Any]:
    return {
        "id": 6473809597,
        "state": "APPROVED",
        "body": body,
        "commit_id": sha,
        "submitted_at": STAMP,
        "user": {"login": login},
    }


def _hold(
    rows: Sequence[guard.IndependentHeadReview],
    *,
    author_model: str = CROSS_FAMILY_AUTHOR,
    head: str = HEAD,
) -> list[str]:
    """Signal 5 hold reasons for ``rows`` at ``head``, under RM#3307's author model by default."""
    return guard.independent_review_hold_reason(rows, head_sha=head, author_model=author_model)


# ------------------------------------------------- the reported defect: a slash is dropped


def test_quoted_slash_model_id_is_parsed_from_an_issue_comment() -> None:
    rows = guard.parse_issue_comments([_comment(_body(f"`{SLASH_MODEL}`"))])
    assert [(row.verdict, row.reviewer_model) for row in rows] == [("PASS", SLASH_MODEL)]


def test_quoted_slash_model_id_is_parsed_from_a_formal_approved_review() -> None:
    rows = guard.parse_github_reviews([_approved(_body(f"`{SLASH_MODEL}`"))])
    assert [(row.verdict, row.reviewer_model, row.head_sha) for row in rows] == [("PASS", SLASH_MODEL, HEAD)]


@pytest.mark.parametrize("author_model", [CROSS_FAMILY_AUTHOR, "grok-4.7-high", "claude-opus-5-5"])
def test_slash_model_pass_clears_the_gate_for_a_cross_family_author(author_model: str) -> None:
    rows = guard.parse_issue_comments([_comment(_body(f"`{SLASH_MODEL}`"))])
    assert _hold(rows, author_model=author_model) == []


# ---------------------------------------------------------------- regression: plain tokens


@pytest.mark.parametrize("model_slot", ["`gemini-4-neon-high`", "gemini-4-neon-high", "gemini"])
def test_plain_model_id_still_parses(model_slot: str) -> None:
    rows = guard.parse_issue_comments([_comment(_body(model_slot))])
    assert [row.reviewer_model for row in rows] == [model_slot.strip("`")]


# ------------------------------------------------------------- independence is not weakened


@pytest.mark.parametrize("author_model", ["agy-desk-1", "gemini-4-neon", SLASH_MODEL])
def test_slash_model_pass_from_the_authors_own_provider_family_is_refused(author_model: str) -> None:
    """The model token is self-declared, so the App login family still vetoes a same-provider pass."""
    rows = guard.parse_github_reviews([_approved(_body(f"`{SLASH_MODEL}`"))])
    assert [row.reviewer_model for row in rows] == [SLASH_MODEL]
    assert _hold(rows, author_model=author_model)


def test_pass_with_no_resolvable_model_is_refused() -> None:
    rows = guard.parse_issue_comments([_comment(_body("Gemini 4 Neon High"), HUB_BOT)])
    assert [row.reviewer_model for row in rows] == [""]
    assert _hold(rows)


def test_slash_model_pass_from_an_untrusted_login_is_refused() -> None:
    body = _body(f"`{SLASH_MODEL}`")
    comments = guard.parse_issue_comments([_comment(body, OUTSIDER)])
    assert comments == []
    assert _hold(comments)
    reviews = guard.parse_github_reviews([_approved(body, OUTSIDER)])
    assert reviews == []
    assert _hold(reviews)


def test_slash_model_pass_pinned_to_a_stale_head_is_refused() -> None:
    rows = guard.parse_github_reviews([_approved(_body(f"`{SLASH_MODEL}`", sha=STALE_HEAD), sha=STALE_HEAD)])
    assert [(row.verdict, row.head_sha) for row in rows] == [("PASS", STALE_HEAD)]
    assert _hold(rows)
    assert _hold(rows, head=STALE_HEAD) == []


@pytest.mark.parametrize(
    "model_slot",
    [f"`{SLASH_MODEL}` / `gpt-5.2`", SLASH_MODEL, "`agy/`", "`/gemini`", "``", "`gemini` extra"],
)
def test_ambiguous_or_empty_model_slot_still_fails_closed(model_slot: str) -> None:
    rows = guard.parse_issue_comments([_comment(_body(model_slot))])
    assert [row.reviewer_model for row in rows] == [""]
    assert _hold(rows)
