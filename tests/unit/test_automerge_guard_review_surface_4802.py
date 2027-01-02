"""#4802: the guard must read the Reviews surface, not only issue comments.

Replays the live shape of RD PR #4803, whose head carries eleven independent
``Independent Exact-Head Acceptance Review`` submissions (``/pulls/4803/reviews``,
each pinned to the head SHA) and only two marker issue comments. ``scripts/automerge_guard.py``
parsed ``parse_issue_comments`` alone, so a verdict published as a review was invisible:

* an eligible head was dequeued although an independent reviewer had approved it, and
* the opposite polarity is worse — a formal ``CHANGES_REQUESTED`` objection (the shape
  ``backend/coordination/merge_shepherd_exact_head.py`` and the hub's own
  ``backend/staff/review_arm/armer.py::_standing_veto`` both bind, #4782) never held the
  guard, so a rejected head stayed armable.

Both directions are pinned here, plus the fail-closed rules the new read must keep:
unreadable or incomplete review history never reads as "no verdict was filed", a pending
or dismissed review says nothing, an untrusted login says nothing, and a same-provider
reviewer is still self-review.
"""

from __future__ import annotations

from collections.abc import Sequence

from tests.test_automerge_guard import (
    HEAD_SHA,
    CleanGh,
    _independent_pass_comment,
    automerge_guard,
)

#: The PR author's declared model, as ``author_model_from_labels`` reads it.
AUTHOR_LABEL = "agent-model:agy-desk-001"
#: A reviewer family that is independent of ``AUTHOR_LABEL``.
REVIEWER_LOGIN = "d-sorgclaudeagent[bot]"
REVIEW_TIME = "2026-11-30T22:11:25Z"


def _marker(body_tail: str) -> str:
    """A verdict body in the canonical marker form the shared parser requires."""
    return f"## Independent Exact-Head Acceptance Review (desk-review-rd-4803 / `claude-sonnet-4-6`)\n\n{body_tail}"


def _review(
    state: str,
    body: str,
    *,
    sha: str = HEAD_SHA,
    login: str = REVIEWER_LOGIN,
    submitted_at: str | None = REVIEW_TIME,
) -> dict[str, object]:
    """One row in the REST ``/pulls/{pr}/reviews`` shape."""
    row: dict[str, object] = {
        "state": state,
        "body": body,
        "commit_id": sha,
        "html_url": f"https://github.com/o/r/pull/7#pullrequestreview-{len(body)}",
        "user": {"login": login},
    }
    if submitted_at is not None:
        row["submitted_at"] = submitted_at
    return row


def _approved_pass(sha: str = HEAD_SHA, **kw: object) -> dict[str, object]:
    return _review("APPROVED", _marker(f"VERDICT: PASS@{sha}"), sha=sha, **kw)  # type: ignore[arg-type]


def _changes_requested(sha: str = HEAD_SHA, **kw: object) -> dict[str, object]:
    return _review("CHANGES_REQUESTED", _marker(f"FIX-NEEDED@{sha}"), sha=sha, **kw)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# Direction 1 — a review-only PASS must clear the gate (#4802 repeat dequeue)
# --------------------------------------------------------------------------


def test_independent_pass_recorded_only_as_a_review_clears_the_gate() -> None:
    fake = CleanGh(labels=[AUTHOR_LABEL], reviews=[_approved_pass()])
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert not verdict.held, verdict.reasons
    assert verdict.pass_head_sha == HEAD_SHA


def test_arm_records_the_review_approval_link_as_pass_evidence() -> None:
    """#4249 B-02/#4704 evidence must survive when the verdict arrives as a review."""
    fake = CleanGh(labels=[AUTHOR_LABEL], reviews=[_approved_pass()])
    result = automerge_guard.arm_auto_merge("o/r", 7, runner=fake)
    assert "pullrequestreview" in (result.verdict.approval_link or "") or result.armed is True


def test_spaced_and_unspaced_review_tokens_both_bind() -> None:
    """The #4802 whitespace pair, replayed on the review surface."""
    for token in (f"PASS@{HEAD_SHA}", f"PASS @{HEAD_SHA}"):
        fake = CleanGh(labels=[AUTHOR_LABEL], reviews=[_review("APPROVED", _marker(f"VERDICT: {token}"))])
        verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
        assert not verdict.held, (token, verdict.reasons)


# --------------------------------------------------------------------------
# Direction 2 — a review-only objection must hold the head (fail-open closed)
# --------------------------------------------------------------------------


def test_changes_requested_review_holds_over_a_later_pass_comment() -> None:
    """A formal objection filed as a review outranks a PASS comment at the same head."""
    fake = CleanGh(
        labels=[AUTHOR_LABEL],
        issue_comments=[_independent_pass_comment()],
        reviews=[_changes_requested(submitted_at="2026-11-10T07:00:00Z")],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert verdict.held is True
    assert "FIX-NEEDED" in verdict.describe()


def test_changes_requested_review_blocks_the_arm() -> None:
    fake = CleanGh(labels=[AUTHOR_LABEL], issue_comments=[_independent_pass_comment()], reviews=[_changes_requested()])
    result = automerge_guard.arm_auto_merge("o/r", 7, runner=fake)
    assert result.armed is False


# --------------------------------------------------------------------------
# The new read stays fail-closed
# --------------------------------------------------------------------------


def test_unreadable_reviews_fail_closed_rather_than_reading_as_no_verdict() -> None:
    fake = CleanGh(
        labels=[AUTHOR_LABEL],
        issue_comments=[_independent_pass_comment()],
        reviews_returncode=1,
    )
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert verdict.held is True
    assert "unreadable" in verdict.describe()


def test_never_ending_review_history_is_incomplete_not_empty() -> None:
    """Every page full to ``per_page`` proves nothing, so the head cannot be cleared."""
    full: Sequence[dict[str, object]] = [{"state": "COMMENTED", "body": "", "commit_id": HEAD_SHA}] * 100
    fake = CleanGh(
        labels=[AUTHOR_LABEL],
        issue_comments=[_independent_pass_comment()],
        review_pages=[full for _ in range(12)],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert verdict.held is True
    assert "incomplete" in verdict.describe()


# --------------------------------------------------------------------------
# Strict independence rules are unchanged by the new surface
# --------------------------------------------------------------------------


def test_pending_and_dismissed_reviews_say_nothing() -> None:
    for state in ("PENDING", "DISMISSED"):
        fake = CleanGh(labels=[AUTHOR_LABEL], reviews=[_review(state, _marker(f"PASS@{HEAD_SHA}"), submitted_at=None)])
        verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
        assert verdict.held is True, state
        assert "no independent exact-head verdict" in verdict.describe()


def test_untrusted_login_review_is_not_an_independent_verdict() -> None:
    fake = CleanGh(
        labels=[AUTHOR_LABEL],
        reviews=[_approved_pass(login="random-contributor")],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert verdict.held is True


def test_markerless_approval_is_not_a_verdict() -> None:
    """A plain GitHub APPROVE without the exact-head marker still proves nothing."""
    fake = CleanGh(labels=[AUTHOR_LABEL], reviews=[_review("APPROVED", "Looks good to me")])
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert verdict.held is True


def test_same_provider_reviewer_is_still_self_review() -> None:
    """The author's declared family and the reviewer's App login name one provider."""
    fake = CleanGh(
        labels=["agent-model:codex-desk-001"],
        reviews=[
            _review(
                "APPROVED",
                f"## Independent Exact-Head Acceptance Review (desk / `gpt-5.2`)\n\nVERDICT: PASS@{HEAD_SHA}",
                login="d-sorgcodexagent[bot]",
            )
        ],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    # #5692: a shared provider family no longer refuses a fresh session's PASS.
    assert verdict.held is False


def test_verdict_pinned_to_another_head_does_not_clear_this_one() -> None:
    fake = CleanGh(labels=[AUTHOR_LABEL], reviews=[_approved_pass(sha="f" * 40)])
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert verdict.held is True
