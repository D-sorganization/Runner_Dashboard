"""An unresolved exact-head FIX-NEEDED / BLOCKED veto outranks a later PASS (#4778).

Replays UD#16059: an independent FIX-NEEDED@d566c2e3 at 17:29:43Z, a shallow APPROVED |
VERDICT: PASS at 18:39:43Z on the same commit, no push between them, and the merged PR
carried four measured functional bugs.
"""

from __future__ import annotations

import pytest
from coordination.merge_shepherd import PRCandidate, evaluate_pr_shepherd_eligibility
from coordination.merge_shepherd_exact_head import (
    HeadReviewPass,
    collect_review_passes_from_comments,
    pass_at_head,
)
from staff.review_arm.armer import ArmOutcome, GitHubArmer
from staff.review_arm.hub_port import review_prompt
from staff.review_arm.policy import Candidate

from scripts import automerge_guard
from shared_scripts.independent_exact_head_review import (
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
    independent_review_hold_reason,
    latest_independent_verdict_at_head,
    parse_independent_review_comment,
    parse_issue_comments,
    unresolved_veto_at_head,
)
from tests.test_staff_review_arm_armer import FakeGitHub, _review_pass
from tests.unit.test_automerge_guard_dequeue_replay_4746 import HEAD as GUARD_HEAD
from tests.unit.test_automerge_guard_dequeue_replay_4746 import MergeQueueGh
from tests.unit.test_merge_shepherd_verdict_boundary import NOW

pytestmark = pytest.mark.unit

HEAD = "d566c2e39972f1fee5aef6f38cf61f77aa916f58"  # pragma: allowlist secret
OLD_HEAD = "1111111111111111111111111111111111111111"
SHEP_HEAD = "a" * 40
OTHER_HEAD = "b" * 40
AUTHOR = "agy-desk-001"
REVIEWER_A = "gpt-99"
REVIEWER_B = "claude-4.6"


def _comment(verdict: str, model: str, at: str, sha: str = HEAD) -> dict[str, object]:
    """A trusted Runner Dashboard verdict comment, in the publisher's own format."""
    return {
        "user": {"login": RUNNER_DASHBOARD_BOT_LOGIN},
        "body": f"### {INDEPENDENT_REVIEW_MARKER} (independent_review / `{model}`) — Verdict: `{verdict} @{sha}`",
        "created_at": at,
        "html_url": f"https://github.com/o/r/issues/7#issuecomment-{at[-6:]}",
    }


# Scope 1: the shared authority keeps the veto alive over a later PASS.


def test_blocked_counts_as_a_veto_without_needing_a_companion_pass() -> None:
    reviews = parse_issue_comments([_comment("BLOCKED", REVIEWER_A, "2026-11-29T17:29:43Z")])
    veto = unresolved_veto_at_head(reviews, head_sha=HEAD)
    assert veto is not None and veto.verdict == "BLOCKED" and veto.html_url
    reasons = independent_review_hold_reason(reviews, head_sha=HEAD, author_model=AUTHOR)
    assert len(reasons) == 1
    assert reasons[0].startswith(f"independent exact-head review is BLOCKED at {HEAD}")


def test_later_pass_does_not_void_the_earlier_fix_needed_at_the_same_head() -> None:
    """The #4778 acceptance case: A rejects, B approves later, nothing was pushed."""
    reviews = parse_issue_comments(
        [
            _comment("FIX-NEEDED", REVIEWER_A, "2026-11-29T17:29:43Z"),
            _comment("PASS", REVIEWER_B, "2026-11-29T18:39:43Z"),
        ]
    )
    assert latest_independent_verdict_at_head(reviews, head_sha=HEAD, author_model=AUTHOR)[0] == "FIX-NEEDED"
    reasons = independent_review_hold_reason(reviews, head_sha=HEAD, author_model=AUTHOR)
    assert len(reasons) == 1
    assert reasons[0].startswith(f"independent exact-head review is FIX-NEEDED at {HEAD}")


def test_arrival_order_does_not_decide_whether_a_head_is_clear() -> None:
    reviews = parse_issue_comments(
        [
            _comment("PASS", REVIEWER_B, "2026-11-29T18:39:43Z"),
            _comment("FIX-NEEDED", REVIEWER_A, "2026-11-29T17:29:43Z"),
        ]
    )
    assert independent_review_hold_reason(reviews, head_sha=HEAD, author_model=AUTHOR)


def test_a_new_commit_clears_the_veto() -> None:
    """The objection bound to the old head is retired by the push that answers it."""
    reviews = parse_issue_comments(
        [
            _comment("FIX-NEEDED", REVIEWER_A, "2026-11-29T17:29:43Z", sha=OLD_HEAD),
            _comment("PASS", REVIEWER_B, "2026-11-29T18:39:43Z"),
        ]
    )
    assert unresolved_veto_at_head(reviews, head_sha=HEAD) is None
    assert independent_review_hold_reason(reviews, head_sha=HEAD, author_model=AUTHOR) == []


def test_explicit_withdrawal_by_the_same_reviewer_clears_the_veto() -> None:
    reviews = parse_issue_comments(
        [
            _comment("FIX-NEEDED", REVIEWER_A, "2026-11-29T17:29:43Z"),
            _comment("WITHDRAWN", REVIEWER_A, "2026-11-29T18:00:00Z"),
            _comment("PASS", REVIEWER_B, "2026-11-29T18:39:43Z"),
        ]
    )
    assert unresolved_veto_at_head(reviews, head_sha=HEAD) is None
    assert independent_review_hold_reason(reviews, head_sha=HEAD, author_model=AUTHOR) == []


def test_only_the_vetoing_reviewer_withdraws_and_retracting_approves_nothing() -> None:
    """Another reviewer's retraction binds nobody; a withdrawal is not a PASS."""
    crossed = parse_issue_comments(
        [
            _comment("FIX-NEEDED", REVIEWER_A, "2026-11-29T17:29:43Z"),
            _comment("WITHDRAWN", REVIEWER_B, "2026-11-29T18:00:00Z"),
        ]
    )
    assert unresolved_veto_at_head(crossed, head_sha=HEAD).reviewer_model == REVIEWER_A
    own = parse_issue_comments(
        [
            _comment("FIX-NEEDED", REVIEWER_A, "2026-11-29T17:29:43Z"),
            _comment("WITHDRAWN", REVIEWER_A, "2026-11-29T18:00:00Z"),
        ]
    )
    assert unresolved_veto_at_head(own, head_sha=HEAD) is None
    assert latest_independent_verdict_at_head(own, head_sha=HEAD, author_model=AUTHOR) == (
        None,
        "no_independent_verdict_at_head",
    )


def test_authors_own_model_cannot_veto_itself_open() -> None:
    """Independence still decides whose objection binds the exact-head gate."""
    reviews = parse_issue_comments([_comment("FIX-NEEDED", AUTHOR, "2026-11-29T17:29:43Z")])
    assert unresolved_veto_at_head(reviews, head_sha=HEAD, author_model=AUTHOR) is None
    assert unresolved_veto_at_head(reviews, head_sha=HEAD) is not None


def test_prose_mention_of_blocked_binds_nothing() -> None:
    body = f"{INDEPENDENT_REVIEW_MARKER} (independent_review / `{REVIEWER_A}`) — this is BLOCKED, see below"
    assert parse_independent_review_comment(body) is None


class _VetoeedHead:
    """The UD#16059 shape on the guard's gh surface: veto, then PASS, one head, no push."""

    def __init__(self) -> None:
        self.inner = MergeQueueGh(
            in_queue=True,
            labels=[f"agent-model:{AUTHOR}"],
            comments=(
                _comment("FIX-NEEDED", REVIEWER_A, "2026-11-29T17:29:43Z", sha=GUARD_HEAD),
                _comment("PASS", REVIEWER_B, "2026-11-29T18:39:43Z", sha=GUARD_HEAD),
            ),
        )

    def __call__(self, cmd):  # type: ignore[no-untyped-def]
        return self.inner(cmd)


def test_guard_holds_dequeues_and_refuses_a_vetoeed_head() -> None:
    """The #4778 acceptance case at the guard: refuse the arm, and leave the queue."""
    fake = _VetoeedHead()
    held = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert held.held is True and "FIX-NEEDED" in held.describe() and held.pass_head_sha == ""
    assert automerge_guard.disarm_if_held("o/r", 7, runner=fake).held is True
    assert fake.inner.in_queue is False, "an unresolved veto must leave the merge queue"
    assert fake.inner.mutation_calls("dequeuePullRequest")
    assert automerge_guard.arm_auto_merge("o/r", 7, runner=fake, require_pass=True).armed is False


# Merge Shepherd: an armed/queued PR under veto must be dequeued and disarmed.


def _queued_candidate(passes: tuple[HeadReviewPass, ...]) -> PRCandidate:
    return PRCandidate(
        "Runner_Dashboard",
        42,
        title="fix: thing",
        state="OPEN",
        is_draft=False,
        mergeable="MERGEABLE",
        checks_status="SUCCESS",
        labels=(),
        head_sha=SHEP_HEAD,
        review_passes=passes,
        review_decision="APPROVED",
        file_paths=(".",),
        is_queued=True,
    )


def test_shepherd_disarms_a_queued_pr_whose_veto_a_later_approve_voided() -> None:
    passes = (
        HeadReviewPass(42, SHEP_HEAD, "reject", "2026-11-29T17:29:43Z", REVIEWER_A, "d-sorg-runner-dashboard[bot]"),
        HeadReviewPass(42, SHEP_HEAD, "approve", "2026-11-29T18:39:43Z", REVIEWER_B),
    )
    decision = evaluate_pr_shepherd_eligibility(_queued_candidate(passes))
    assert decision.detail == "rejected_at_head", "the pass must leave the queue, not stay armed"


def test_shepherd_still_clears_a_veto_answered_by_a_new_head() -> None:
    passes = (
        HeadReviewPass(42, OTHER_HEAD, "reject", "2026-11-29T17:29:43Z", REVIEWER_A),
        HeadReviewPass(42, SHEP_HEAD, "approve", "2026-11-29T18:39:43Z", REVIEWER_B),
    )
    assert pass_at_head(passes, pr=42, head_sha=SHEP_HEAD, now=NOW)[0] is True


def test_shepherd_honours_an_explicit_withdrawal_at_the_same_head() -> None:
    passes = (
        HeadReviewPass(42, SHEP_HEAD, "reject", "2026-11-29T17:29:43Z", REVIEWER_A, "d-sorg-runner-dashboard[bot]"),
        HeadReviewPass(42, SHEP_HEAD, "withdraw", "2026-11-29T18:00:00Z", REVIEWER_A, "d-sorg-runner-dashboard[bot]"),
        HeadReviewPass(42, SHEP_HEAD, "approve", "2026-11-29T18:39:43Z", REVIEWER_B),
    )
    assert pass_at_head(passes, pr=42, head_sha=SHEP_HEAD, now=NOW)[0] is True


def test_comment_withdrawal_marker_becomes_a_withdraw_row() -> None:
    comment = _comment("WITHDRAWN", REVIEWER_A, "2026-11-29T18:00:00Z")
    rows = collect_review_passes_from_comments(
        [{"body": comment["body"], "createdAt": comment["created_at"], "author": comment["user"]}],
        pr=7,
        author_login="d-sorggeminiagent[bot]",
    )
    assert [r.verdict for r in rows] == ["withdraw"]


# Scope 2: reviewer preflight — never arm a head that already carries a veto.


class _ArmerGitHub(FakeGitHub):
    """The armer fake, pinned to the head under review, serving verdict comments."""

    def __init__(self, comments: list[dict[str, object]] = ()) -> None:
        super().__init__(head=HEAD, arm_result_head=HEAD)
        self.comments = comments

    def rest_get(self, path: str):  # type: ignore[no-untyped-def]
        if "/comments" in path:
            return self.comments
        return super().rest_get(path)


def _arm(comments: list[dict[str, object]]) -> tuple[ArmOutcome, _ArmerGitHub]:
    gh = _ArmerGitHub(comments)
    return GitHubArmer(graphql=gh.graphql, rest_get=gh.rest_get).arm(
        "Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),)
    ), gh


@pytest.mark.parametrize("verdict", ["FIX-NEEDED", "BLOCKED"])
def test_armer_refuses_to_arm_a_head_that_already_carries_a_veto(verdict: str) -> None:
    out, gh = _arm(
        [
            _comment(verdict, REVIEWER_A, "2026-11-29T17:29:43Z"),
            _comment("PASS", REVIEWER_B, "2026-11-29T18:39:43Z"),
        ]
    )
    assert out.armed is False and verdict in out.detail
    assert gh.mutations == [], "the veto must abort before any arm mutation is sent"


@pytest.mark.parametrize(
    "comments",
    [
        [_comment("PASS", REVIEWER_B, "2026-11-29T18:39:43Z")],
        [
            _comment("FIX-NEEDED", REVIEWER_A, "2026-11-29T17:29:43Z"),
            _comment("WITHDRAWN", REVIEWER_A, "2026-11-29T18:00:00Z"),
            _comment("PASS", REVIEWER_B, "2026-11-29T18:39:43Z"),
        ],
    ],
    ids=["clean", "withdrawn"],
)
def test_armer_arms_a_head_without_a_standing_veto(comments: list[dict[str, object]]) -> None:
    out, gh = _arm(comments)
    assert out.armed is True
    gh.assert_never_merged()


def test_armer_treats_an_unreadable_verdict_history_as_a_refusal() -> None:
    class _Unreadable(_ArmerGitHub):
        def rest_get(self, path: str):  # type: ignore[no-untyped-def]
            if "/comments" in path:
                raise OSError("GitHub comments unavailable")
            return super().rest_get(path)

    gh = _Unreadable()
    out = GitHubArmer(graphql=gh.graphql, rest_get=gh.rest_get).arm(
        "Tools", 7, HEAD, holds=frozenset(), review_passes=(_review_pass(HEAD),)
    )
    assert out.armed is False and "verdict" in out.detail.lower() and gh.mutations == []


def test_review_prompt_carries_the_veto_preflight_contract() -> None:
    prompt = review_prompt(Candidate("Runner_Dashboard", 7, HEAD), 1)
    assert "FIX-NEEDED" in prompt and "BLOCKED" in prompt and "do not approve" in prompt.lower()
