"""The three blocking PR #4782 review findings against the #4778 veto semantics.

F1: a WITHDRAWN recorded *before* a later FIX-NEEDED from the same reviewer must not
    clear that later objection (shared_scripts and the shepherd's pass_at_head).
F2: dashboard-published verdicts all share the ``d-sorg-runner-dashboard[bot]`` login;
    a retraction keyed to that login retires every model's veto at once (#4782).
F3: review-arm's ``_standing_veto`` read only Issue Comments, so a formal
    CHANGES_REQUESTED review — the publisher's own FIX-NEEDED surface — was invisible.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from coordination.merge_shepherd_exact_head import (
    HeadReviewPass,
    collect_review_passes_from_comments,
    pass_at_head,
)
from staff.review_arm.armer import GitHubArmer

from shared_scripts.independent_exact_head_review import (
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
    independent_review_hold_reason,
    parse_issue_comments,
    unresolved_veto_at_head,
    withdrawn_reviewer_models,
)
from tests.test_staff_review_arm_armer import FakeGitHub, _review_pass

pytestmark = pytest.mark.unit

HEAD = "e" * 40
AUTHOR = "agy-desk-001"
REVIEWER_A = "claude-4.6"
REVIEWER_B = "gpt-99"
NOW = datetime(2026, 11, 29, 19, 0, tzinfo=UTC)

T_VETO = "2026-11-29T17:29:43Z"
T_EARLY = "2026-11-29T17:00:00Z"
T_WITHDRAW = "2026-11-29T18:00:00Z"
T_PASS = "2026-11-29T18:39:43Z"


def _comment(verdict: str, model: str, at: str, sha: str = HEAD, *, stamp_key: str = "created_at") -> dict[str, object]:
    body = f"### {INDEPENDENT_REVIEW_MARKER} (independent_review / `{model}`) — Verdict: `{verdict} @{sha}`"
    return {
        "user": {"login": RUNNER_DASHBOARD_BOT_LOGIN},
        "body": body,
        stamp_key: at,
        "html_url": f"https://github.com/o/r/issues/7#issuecomment-{at[-6:]}",
    }


def _gh_comment(verdict: str, model: str, at: str, sha: str = HEAD) -> dict[str, object]:
    """The same publisher comment in the shape merge_shepherd's GraphQL node carries."""
    return {
        "body": _comment(verdict, model, at, sha)["body"],
        "createdAt": at,
        "author": {"login": RUNNER_DASHBOARD_BOT_LOGIN},
    }


# ── Finding 1: withdrawal ordering in the shared authority ──────────────────


def test_an_earlier_withdrawal_never_clears_a_later_veto() -> None:
    """WITHDRAWN(A, t=1) -> FIX-NEEDED(A, t=2): the retraction predates the objection."""
    reviews = parse_issue_comments(
        [
            _comment("WITHDRAWN", REVIEWER_A, T_EARLY),
            _comment("FIX-NEEDED", REVIEWER_A, T_VETO),
        ]
    )
    assert withdrawn_reviewer_models(reviews, head_sha=HEAD) == frozenset()
    veto = unresolved_veto_at_head(reviews, head_sha=HEAD)
    assert veto is not None and veto.verdict == "FIX-NEEDED"
    reasons = independent_review_hold_reason(reviews, head_sha=HEAD, author_model=AUTHOR)
    assert len(reasons) == 1
    assert reasons[0].startswith(f"independent exact-head review is FIX-NEEDED at {HEAD}")


def test_a_withdrawal_at_the_same_instant_does_not_retire_the_veto() -> None:
    """Equal timestamps cannot prove the retraction answered the objection: fail closed."""
    reviews = parse_issue_comments(
        [
            _comment("FIX-NEEDED", REVIEWER_A, T_VETO),
            _comment("WITHDRAWN", REVIEWER_A, T_VETO),
        ]
    )
    assert withdrawn_reviewer_models(reviews, head_sha=HEAD) == frozenset()
    assert unresolved_veto_at_head(reviews, head_sha=HEAD) is not None


def test_a_veto_without_a_timestamp_cannot_be_retired_by_a_withdrawal() -> None:
    reviews = parse_issue_comments(
        [
            _comment("FIX-NEEDED", REVIEWER_A, "", stamp_key="created_at"),
            _comment("WITHDRAWN", REVIEWER_A, T_WITHDRAW),
        ]
    )
    assert withdrawn_reviewer_models(reviews, head_sha=HEAD) == frozenset()
    assert unresolved_veto_at_head(reviews, head_sha=HEAD) is not None


def test_a_withdrawal_after_the_veto_still_clears_it() -> None:
    """The intended #4778 retirement keeps working: retraction is the reviewer's last word."""
    reviews = parse_issue_comments(
        [
            _comment("FIX-NEEDED", REVIEWER_A, T_VETO),
            _comment("WITHDRAWN", REVIEWER_A, T_WITHDRAW),
        ]
    )
    assert withdrawn_reviewer_models(reviews, head_sha=HEAD) == frozenset({REVIEWER_A})
    assert unresolved_veto_at_head(reviews, head_sha=HEAD) is None


# ── Finding 1 mirror: the shepherd's pass_at_head ordering ──────────────────


def test_pass_at_head_ignores_a_withdrawal_dated_before_the_veto() -> None:
    passes = (
        HeadReviewPass(42, HEAD, "withdraw", T_EARLY, REVIEWER_A),
        HeadReviewPass(42, HEAD, "reject", T_VETO, REVIEWER_A, "d-sorg-runner-dashboard[bot]"),
        HeadReviewPass(42, HEAD, "approve", T_PASS, REVIEWER_B),
    )
    assert pass_at_head(passes, pr=42, head_sha=HEAD, now=NOW) == (False, "rejected_at_head")


def test_pass_at_head_still_honours_a_later_withdrawal() -> None:
    passes = (
        HeadReviewPass(42, HEAD, "reject", T_VETO, REVIEWER_A, "d-sorg-runner-dashboard[bot]"),
        HeadReviewPass(42, HEAD, "withdraw", T_WITHDRAW, REVIEWER_A, "d-sorg-runner-dashboard[bot]"),
        HeadReviewPass(42, HEAD, "approve", T_PASS, REVIEWER_B),
    )
    assert pass_at_head(passes, pr=42, head_sha=HEAD, now=NOW)[0] is True


# ── Finding 2: reviewer identity across the shared bot publisher ────────────


def test_comment_rows_are_keyed_to_the_marker_model_not_the_shared_bot_login() -> None:
    comments = [
        _gh_comment("FIX-NEEDED", REVIEWER_A, T_VETO),
        _gh_comment("WITHDRAWN", REVIEWER_B, T_WITHDRAW),
    ]
    rows = collect_review_passes_from_comments(comments, pr=7, author_login="d-sorggeminiagent[bot]")
    assert sorted((row.verdict, row.reviewer_model) for row in rows) == [
        ("reject", REVIEWER_A),
        ("withdraw", REVIEWER_B),
    ]


def test_a_withdrawn_from_one_model_keeps_another_models_veto_standing() -> None:
    """One shared-login retraction must not silence every model's objection at once."""
    comments = [
        _gh_comment("FIX-NEEDED", REVIEWER_A, T_VETO),
        _gh_comment("WITHDRAWN", REVIEWER_B, T_WITHDRAW),
    ]
    rows = collect_review_passes_from_comments(comments, pr=7, author_login="d-sorggeminiagent[bot]")
    passes = (*rows, HeadReviewPass(7, HEAD, "approve", T_PASS, REVIEWER_B))
    assert pass_at_head(passes, pr=7, head_sha=HEAD, now=NOW) == (False, "rejected_at_head")


def test_the_named_reviewer_can_still_retire_their_own_veto_at_the_shepherd() -> None:
    comments = [
        _gh_comment("FIX-NEEDED", REVIEWER_A, T_VETO),
        _gh_comment("WITHDRAWN", REVIEWER_A, T_WITHDRAW),
    ]
    rows = collect_review_passes_from_comments(comments, pr=7, author_login="d-sorggeminiagent[bot]")
    passes = (*rows, HeadReviewPass(7, HEAD, "approve", T_PASS, REVIEWER_B))
    assert pass_at_head(passes, pr=7, head_sha=HEAD, now=NOW)[0] is True


# ── Finding 3: formal GitHub reviews in the armer's veto preflight ──────────


def _changes_requested(login: str = "dieterolson", sha: str = HEAD, at: str = T_VETO) -> dict[str, object]:
    return {
        "user": {"login": login},
        "state": "CHANGES_REQUESTED",
        "body": "",
        "commit_id": sha,
        "submitted_at": at,
        "html_url": "https://github.com/o/r/pull/7#discussion_r1",
    }


def _bot_review(verdict: str, model: str, at: str, state: str = "COMMENTED", sha: str = HEAD) -> dict[str, object]:
    return {
        "user": {"login": RUNNER_DASHBOARD_BOT_LOGIN},
        "state": state,
        "body": f"### {INDEPENDENT_REVIEW_MARKER} (independent_review / `{model}`) — Verdict: `{verdict} @{sha}`",
        "commit_id": sha,
        "submitted_at": at,
        "html_url": "https://github.com/o/r/pull/7#discussion_r2",
    }


_RAISE = object()


class _ArmerGitHub(FakeGitHub):
    """The armer fake with explicit control over both verdict surfaces."""

    def __init__(self, *, comments: list[dict[str, object]], reviews: list[dict[str, object]] | object) -> None:
        super().__init__(head=HEAD, arm_result_head=HEAD)
        self.comments = comments
        self.reviews = reviews

    def rest_get(self, path: str):  # type: ignore[no-untyped-def]
        if "/comments" in path:
            return list(self.comments)
        if "/reviews" in path:
            if self.reviews is _RAISE:
                raise OSError("GitHub reviews unavailable")
            return list(self.reviews)
        return super().rest_get(path)


def _arm(*, comments: list[dict[str, object]] | None = None, reviews: list[dict[str, object]] | object = None) -> tuple:
    gh = _ArmerGitHub(comments=[] if comments is None else comments, reviews=[] if reviews is None else reviews)
    outcome = GitHubArmer(graphql=gh.graphql, rest_get=gh.rest_get).arm(
        "Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),)
    )
    return outcome, gh


def test_parse_github_reviews_binds_a_formal_changes_requested_to_its_commit() -> None:
    from shared_scripts import independent_exact_head_review as ieer

    rows = ieer.parse_github_reviews([_changes_requested()])
    assert len(rows) == 1
    assert rows[0].verdict == "FIX-NEEDED" and rows[0].head_sha == HEAD and rows[0].reviewer_model == "dieterolson"


def test_parse_github_reviews_reads_trusted_marker_verdicts_and_skips_the_rest() -> None:
    from shared_scripts import independent_exact_head_review as ieer

    plain = {"user": {"login": "someone"}, "state": "COMMENTED", "body": "looks fine", "commit_id": HEAD}
    untrusted = dict(_bot_review("FIX-NEEDED", REVIEWER_A, T_VETO))
    untrusted["user"] = {"login": "random-human"}
    dismissed = _changes_requested()
    dismissed["state"] = "DISMISSED"
    rows = ieer.parse_github_reviews([plain, untrusted, dismissed, _bot_review("WITHDRAWN", REVIEWER_A, T_WITHDRAW)])
    assert [(row.verdict, row.reviewer_model) for row in rows] == [("WITHDRAWN", REVIEWER_A)]


def test_armer_refuses_a_head_with_a_formal_changes_requested_review() -> None:
    outcome, gh = _arm(reviews=[_changes_requested()])
    assert outcome.armed is False and "FIX-NEEDED" in outcome.detail
    assert gh.mutations == [], "the formal review must abort before any arm mutation is sent"


def test_armer_arms_once_the_review_surface_objection_is_withdrawn() -> None:
    outcome, gh = _arm(
        reviews=[
            _bot_review("FIX-NEEDED", REVIEWER_A, T_VETO, state="CHANGES_REQUESTED"),
            _bot_review("WITHDRAWN", REVIEWER_A, T_WITHDRAW),
        ]
    )
    assert outcome.armed is True
    gh.assert_never_merged()


def test_armer_ignores_an_untrusted_marker_inside_a_plain_review() -> None:
    untrusted = _bot_review("FIX-NEEDED", REVIEWER_A, T_VETO)
    untrusted["user"] = {"login": "random-human"}
    outcome, gh = _arm(reviews=[untrusted])
    assert outcome.armed is True
    gh.assert_never_merged()


def test_armer_refuses_when_the_reviews_surface_is_unreadable() -> None:
    outcome, gh = _arm(reviews=_RAISE)
    assert outcome.armed is False and "verdict" in outcome.detail.lower()
    assert gh.mutations == []
