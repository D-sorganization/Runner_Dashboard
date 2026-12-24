"""RD #4831: a stale manual dequeue must not outlive a newer independent exact-head PASS.

The shepherd's own queue hygiene (RD #4787) dequeues an armed PR that has no verdict at
head. The dequeue is itself a ``manual`` removal, so the next pass suppressed the head and
the PR could never come back -- even after a different provider approved that exact head.
Only an owner or Barb ``retry authorized`` note used to release it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from coordination.merge_shepherd import (
    IneligibleReason,
    PRCandidate,
    ShepherdAction,
    evaluate_pr_shepherd_eligibility,
    has_deterministic_failure_or_unauthorized_requeue,
)
from coordination.merge_shepherd_exact_head import (
    HeadReviewPass,
    pass_at_head,
    superseding_pass_stamp,
    utc_stamp,
)
from coordination.merge_shepherd_pass import plan_repo_disarms, plan_repo_pass
from coordination.merge_shepherd_requeue import suppression_detail

from tests.unit.test_merge_shepherd_pass import _open_pr_node

REPO = "D-sorganization/Runner_Dashboard"
PR = 71
HEAD = "a" * 40
HEAD_AT = "2026-11-24T21:50:00Z"
DEQUEUED_AT = "2026-11-24T23:07:31Z"
PASS_AFTER = "2026-11-24T23:30:00Z"
PASS_BEFORE = "2026-11-24T22:00:00Z"

# plan_repo_disarms reads the real clock (no injectable ``now``), so the planner cases need
# a PASS inside the 72 h window of whenever the suite runs (#4414).
LIVE_CLOCK = datetime.now(UTC)
_STAMP = "%Y-%m-%dT%H:%M:%SZ"
LIVE_HEAD_AT = (LIVE_CLOCK - timedelta(hours=5)).strftime(_STAMP)
LIVE_DEQUEUED_AT = (LIVE_CLOCK - timedelta(hours=2)).strftime(_STAMP)
LIVE_PASS_AFTER = (LIVE_CLOCK - timedelta(hours=1)).strftime(_STAMP)
LIVE_PASS_BEFORE = (LIVE_CLOCK - timedelta(hours=3)).strftime(_STAMP)


def _removal(at: str, reason: str) -> tuple[str, str]:
    """A removal row in the casefolded shape :func:`evidence_from_node` produces."""
    return (at, reason.casefold())


def _owner_note(at: str, body: str, login: str = "dieterolson") -> tuple[str, str, str]:
    return (at, login, body)


def _head_pass(recorded_at: str, *, verdict: str = "approve", head: str = HEAD) -> HeadReviewPass:
    return HeadReviewPass(pr=PR, head_sha=head, verdict=verdict, recorded_at=recorded_at)


def _deterministic_failures() -> list[tuple[str, str, str, str]]:
    signature = "hash-seed determinism+stale generated typescript"
    return [
        (HEAD, "deterministic", signature, "2026-11-24T22:05:00Z"),
        (HEAD, "deterministic", signature, "2026-11-24T22:40:00Z"),
    ]


def _manual_dequeue(**kwargs: object) -> str:
    base: dict[str, object] = {
        "head_sha": HEAD,
        "head_committed_at": HEAD_AT,
        "removals": [_removal(DEQUEUED_AT, "MANUAL")],
        "failures": [],
        "comments": [],
    }
    base.update(kwargs)
    return suppression_detail(**base)  # type: ignore[arg-type]


def test_newer_independent_pass_clears_a_stale_manual_dequeue() -> None:
    assert _manual_dequeue(superseding_pass_at=PASS_AFTER) == ""


def test_pass_recorded_before_the_dequeue_leaves_the_hold() -> None:
    assert _manual_dequeue(superseding_pass_at=PASS_BEFORE) == "manual_dequeue"


def test_missing_pass_stamp_leaves_the_hold() -> None:
    assert _manual_dequeue() == "manual_dequeue"


def test_pass_does_not_clear_a_deterministic_merge_group_hold() -> None:
    detail = _manual_dequeue(failures=_deterministic_failures(), superseding_pass_at=PASS_AFTER)
    assert detail == "deterministic_merge_group"


def test_pass_does_not_clear_a_truncated_queue_history() -> None:
    detail = _manual_dequeue(queue_history_truncated=True, superseding_pass_at=PASS_AFTER)
    assert detail == "incomplete_queue_history"


def test_pass_does_not_overrule_an_owner_unarmed_instruction() -> None:
    comments = [_owner_note("2026-11-24T23:20:00Z", "do not requeue this head")]
    detail = _manual_dequeue(comments=comments, superseding_pass_at=PASS_AFTER)
    assert detail == "owner_unarmed"


def test_utc_stamp_sorts_against_graphql_timeline_stamps() -> None:
    """Run-store ISO offsets must compare with GraphQL ``...Z`` stamps, not leak ``+00:00``."""
    assert utc_stamp("2026-11-25T01:30:00+02:00") == PASS_AFTER
    assert utc_stamp(PASS_AFTER) == PASS_AFTER
    assert utc_stamp("not-a-stamp") == ""
    assert utc_stamp("") == ""


def test_superseding_pass_stamp_requires_a_fresh_approve_at_head() -> None:
    now = datetime(2026, 11, 24, 23, 45, tzinfo=UTC)
    assert superseding_pass_stamp([_head_pass(PASS_AFTER)], pr=PR, head_sha=HEAD, now=now) == PASS_AFTER


def test_superseding_pass_stamp_is_empty_for_another_head() -> None:
    assert superseding_pass_stamp([_head_pass(PASS_AFTER, head="b" * 40)], pr=PR, head_sha=HEAD) == ""


def test_superseding_pass_stamp_is_empty_once_the_ttl_expires() -> None:
    passes = [_head_pass("2026-11-20T23:30:00Z")]
    now = datetime(2026, 11, 25, 0, 0, tzinfo=UTC)
    assert pass_at_head(passes, pr=PR, head_sha=HEAD, now=now)[1] == "stale_unverified"
    assert superseding_pass_stamp(passes, pr=PR, head_sha=HEAD, now=now) == ""


def test_superseding_pass_stamp_is_empty_while_a_veto_holds_the_head() -> None:
    passes = [_head_pass(PASS_AFTER), _head_pass(PASS_BEFORE, verdict="reject")]
    assert superseding_pass_stamp(passes, pr=PR, head_sha=HEAD) == ""


def test_legacy_retry_suppression_cleared_by_a_later_pass() -> None:
    suppressed, reason = has_deterministic_failure_or_unauthorized_requeue(
        [{"createdAt": DEQUEUED_AT, "reason": "dequeued"}],
        [],
        head_sha=HEAD,
        head_committed_at=HEAD_AT,
        superseding_pass_at=PASS_AFTER,
    )
    assert (suppressed, reason) == (False, "")


def test_legacy_retry_suppression_holds_when_the_pass_is_older() -> None:
    suppressed, reason = has_deterministic_failure_or_unauthorized_requeue(
        [{"createdAt": DEQUEUED_AT, "reason": "dequeued"}],
        [],
        head_sha=HEAD,
        head_committed_at=HEAD_AT,
        superseding_pass_at=PASS_BEFORE,
    )
    assert (suppressed, reason) == (True, "manual_dequeue_without_authorization")


def test_legacy_pass_does_not_overrule_an_owner_unarmed_note() -> None:
    comments = [
        {
            "createdAt": "2026-11-24T23:20:00Z",
            "author": {"login": "dieterolson"},
            "body": "deliberately unarmed",
        }
    ]
    suppressed, reason = has_deterministic_failure_or_unauthorized_requeue(
        [{"createdAt": DEQUEUED_AT, "reason": "dequeued"}],
        comments,
        head_sha=HEAD,
        head_committed_at=HEAD_AT,
        superseding_pass_at=PASS_AFTER,
    )
    assert (suppressed, reason) == (True, "unarmed_owner_direction")


def test_legacy_pass_does_not_clear_a_deterministic_failure_note() -> None:
    comments = [
        {
            "createdAt": "2026-11-24T23:20:00Z",
            "author": {"login": "d-sorgclaudeagent"},
            "body": f"deterministic failure on head {HEAD[:7]} after merge_group twice",
        }
    ]
    suppressed, reason = has_deterministic_failure_or_unauthorized_requeue(
        [{"createdAt": DEQUEUED_AT, "reason": "dequeued"}],
        comments,
        head_sha=HEAD,
        head_committed_at=HEAD_AT,
        superseding_pass_at=PASS_AFTER,
    )
    assert (suppressed, reason) == (True, "deterministic_failure_unchanged_head")


def test_candidate_hold_survives_without_a_pass_and_replays_with_one() -> None:
    removals = [_removal(DEQUEUED_AT, "MANUAL")]

    def candidate(passes: list[HeadReviewPass]) -> PRCandidate:
        return PRCandidate(
            repo=REPO,
            pr_number=PR,
            head_sha=HEAD,
            head_committed_at=HEAD_AT,
            queue_removals=tuple(removals),
            review_passes=tuple(passes),
            now=datetime(2026, 11, 24, 23, 45, tzinfo=UTC),
        )

    held = evaluate_pr_shepherd_eligibility(candidate([]))
    assert held.action == ShepherdAction.SKIP
    assert held.reason == IneligibleReason.MANUAL_DEQUEUE

    replayed = evaluate_pr_shepherd_eligibility(candidate([_head_pass(PASS_AFTER)]))
    assert replayed.reason != IneligibleReason.MANUAL_DEQUEUE
    assert replayed.reason != IneligibleReason.RETRY_SUPPRESSED


def _planner_node(*, auto_merge: bool, dequeued_at: str) -> dict:
    node = _open_pr_node(PR, paths=["docs/readme.md"])
    node["headRefOid"] = HEAD
    node["commits"]["nodes"][0]["commit"]["committedDate"] = LIVE_HEAD_AT
    if auto_merge:
        node["autoMergeRequest"] = {"enabledAt": LIVE_HEAD_AT}
    node["timelineItems"] = {"nodes": [{"createdAt": dequeued_at, "reason": "MANUAL"}]}
    return node


def _plan(node: dict, passes: list[HeadReviewPass], now: datetime) -> tuple[list, list]:
    arms, _, backoff = plan_repo_pass(
        REPO,
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=passes,
        now=now,
    )
    assert backoff is False
    disarms = plan_repo_disarms(
        REPO,
        [node],
        skip_list=frozenset(),
        holds=(),
        live=False,
        review_passes=passes,
    )
    return arms, disarms


def test_planner_holds_an_unreviewed_dequeue_and_replays_after_the_pass() -> None:
    node = _planner_node(auto_merge=False, dequeued_at=LIVE_DEQUEUED_AT)

    arms, _ = _plan(node, [_head_pass(LIVE_PASS_BEFORE)], LIVE_CLOCK)
    assert arms == []

    replayed, disarms = _plan(node, [_head_pass(LIVE_PASS_AFTER)], LIVE_CLOCK)
    assert [action.pr_number for action in replayed] == [PR]
    assert disarms == []


def test_planner_no_longer_disarms_a_superseded_dequeue() -> None:
    node = _planner_node(auto_merge=True, dequeued_at=LIVE_DEQUEUED_AT)

    _, held = _plan(node, [_head_pass(LIVE_PASS_BEFORE)], LIVE_CLOCK)
    assert [action.detail for action in held] == ["manual_dequeue"]

    _, released = _plan(node, [_head_pass(LIVE_PASS_AFTER)], LIVE_CLOCK)
    assert released == []
