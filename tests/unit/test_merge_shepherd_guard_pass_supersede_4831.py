"""RD #4831 production replay: every surface of the stale-dequeue rule must see the PASS.

#4835 taught the shepherd's requeue rule a ``superseding_pass_at`` stamp, yet the
16:46Z and 17:08Z merge-shepherd runs (Actions 46695165308 / 46699549118) still
disarmed UD#16080 and skipped RD#4807 for ``manual_dequeue`` after Claude approved
both exact heads. Two surfaces kept holding:

1. ``scripts/automerge_guard.py`` calls the canonical evaluator WITHOUT the stamp,
   so every guard-based arm/re-queue (``--arm``, the shepherd executor,
   ``enqueue_stalled_pr``) refuses an unchanged head even when the guard itself has
   just certified an independent PASS at it.
2. the shepherd reads PR nodes through GraphQL, where GitHub renders a bot account
   without the REST ``[bot]`` suffix, so ``_login_provider`` named no provider for
   ``d-sorgclaudeagent`` and every GitHub-surface approval failed the independence
   test before the stamp could be built.

Negative controls (Bob's audit): a PASS at a commit two PRs share supersedes only
the dequeue of the PR it was recorded on; a second scan after the re-arm repeats no
actions; and no PASS outranks an owner's unarmed instruction or releases an
expired approval.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from coordination.merge_shepherd_exact_head import _login_provider
from coordination.merge_shepherd_pass import plan_repo_disarms, plan_repo_pass

from scripts import automerge_guard
from tests.test_automerge_guard import HEAD_SHA, FakeGh
from tests.unit.test_automerge_guard_queue_hygiene_4784 import _QueueTimelineGh
from tests.unit.test_merge_shepherd_pass import _open_pr_node

pytestmark = pytest.mark.unit

REPO = "D-sorganization/Runner_Dashboard"
HEAD = "a" * 40
STAMP = "%Y-%m-%dT%H:%M:%SZ"
#: plan_repo_disarms reads the real clock, so every PASS here sits inside the
#: 72 h window of whenever the suite runs (same shape as the #4831 planner tests).
LIVE_CLOCK = datetime.now(UTC)

#: RD#4807's own evidence: codex head, Claude App approvals, shepherd dequeue at 16:35:42Z.
#: UD#16080 adds the queue+armed node the 16:46Z pass found.
GUARD_AUTHOR_LABEL = "agent-model:gpt-5-codex"
CLAUDE_BOT = "d-sorgclaudeagent[bot]"
CLAUDE_GRAPHQL = "d-sorgclaudeagent"


def _ago(hours: float) -> str:
    return (LIVE_CLOCK - timedelta(hours=hours)).strftime(STAMP)


def _marker_body(sha: str) -> str:
    return (
        "## Independent Exact-Head Acceptance Review (`review-4807` / `claude-sonnet-4-6`)\n\n"
        f"**Head verified:** {sha}\n\n---\n\nPASS @{sha}\n"
    )


# ---------------------------------------------------------------------------
# 1. The guard's #4678 arm refusal honours a newer independent exact-head PASS
# ---------------------------------------------------------------------------


def _approved_review(submitted_at: str) -> dict[str, Any]:
    """A REST ``/pulls/{pr}/reviews`` row: the 16:59:13Z / 17:00:21Z approvals."""
    return {
        "state": "APPROVED",
        "submitted_at": submitted_at,
        "user": {"login": CLAUDE_BOT},
        "commit_id": HEAD_SHA,
        "body": _marker_body(HEAD_SHA),
        "html_url": "https://github.com/o/r/pull/1#pullrequestreview-1",
    }


def _guard_gh(*, removal_at: str, pass_at: str = "", author_model: bool = True, **kw: Any) -> FakeGh:
    """A guard read of the unchanged head: one manual queue removal in the timeline.

    ``author_model=False`` leaves Signal 5 inert (no declared model, no verdicts), so
    the fixture isolates the #4678 re-queue seam the assertion is about.
    """
    reviews = [_approved_review(pass_at)] if pass_at else []
    return _QueueTimelineGh(
        queue_events=[(removal_at, "removed_from_merge_queue", "manual")],
        reviews=reviews,
        labels=[GUARD_AUTHOR_LABEL] if author_model else [],
        head_date=_ago(150),
        **kw,
    )


def test_verdict_carries_the_independent_pass_stamp() -> None:
    """DbC on the seam: a certified PASS names the row that certified it."""
    fake = _guard_gh(removal_at=_ago(3), pass_at=_ago(1))
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is False
    assert verdict.pass_head_sha == HEAD_SHA
    assert verdict.pass_created_at == _ago(1)


def test_guard_arm_proceeds_when_independent_pass_postdates_the_dequeue() -> None:
    """RD#4807 replay: dequeue 16:35:42Z, Claude approvals 16:59-17:00Z, arm allowed."""
    fake = _guard_gh(removal_at=_ago(3), pass_at=_ago(1))
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail
    assert "re-queue suppressed" not in result.detail


def test_guard_arm_refused_when_the_pass_predates_the_dequeue() -> None:
    """The supersession is chronological: an older PASS releases nothing (#4831)."""
    fake = _guard_gh(removal_at=_ago(1), pass_at=_ago(3))
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False
    assert "manual_dequeue_without_authorization" in result.detail
    assert fake.armed is False


def test_guard_arm_refused_without_any_pass_at_head() -> None:
    """No verdict at all keeps today's refusal — the gate never invents a release."""
    fake = _guard_gh(removal_at=_ago(1), author_model=False)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False
    assert "manual_dequeue_without_authorization" in result.detail
    assert fake.armed is False


def test_expired_pass_does_not_supersede_the_dequeue() -> None:
    """TTL parity with the planner: an 80 h-old PASS is outside the 72 h window."""
    fake = _guard_gh(removal_at=_ago(100), pass_at=_ago(80))
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False
    assert "manual_dequeue_without_authorization" in result.detail
    assert fake.armed is False


def test_pass_never_outranks_an_owner_unarmed_instruction() -> None:
    """The owner veto survives: armed again only on an authorized retry (#4831)."""
    fake = _guard_gh(
        removal_at=_ago(3),
        pass_at=_ago(1),
        issue_comments=[
            {
                "created_at": _ago(0.5),
                "body": "deliberately unarmed per owner direction",
                "user": {"login": "dieterolson"},
            }
        ],
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False
    assert "unarmed_owner_direction" in result.detail
    assert fake.armed is False


def test_requeue_suppression_reason_honours_the_stamp_seam() -> None:
    """DbC on the public helper: the stamp parameter is what releases the hold."""
    fake = _guard_gh(removal_at=_ago(3))
    assert (
        automerge_guard.requeue_suppression_reason("o/r", 1, head_sha=HEAD_SHA, runner=fake)
        == "manual_dequeue_without_authorization"
    )
    assert (
        automerge_guard.requeue_suppression_reason(
            "o/r", 1, head_sha=HEAD_SHA, runner=fake, superseding_pass_at=_ago(1)
        )
        == ""
    )


# ---------------------------------------------------------------------------
# 2. Bob's shared-commit negative control on the guard
# ---------------------------------------------------------------------------


def test_shared_commit_only_the_approved_pr_clears() -> None:
    """Two PRs, one commit, one PASS: only the approved PR's hold lifts."""
    removal = _ago(3)
    fake_a = _guard_gh(removal_at=removal, pass_at=_ago(1))
    fake_b = _guard_gh(removal_at=removal, author_model=False)
    assert automerge_guard.arm_auto_merge("o/r", 1, runner=fake_a).armed is True
    result_b = automerge_guard.arm_auto_merge("o/r", 2, runner=fake_b)
    assert result_b.armed is False
    assert "manual_dequeue_without_authorization" in result_b.detail
    assert fake_b.armed is False, "PR B's head was never approved; it must not be armed"


def test_second_guard_scan_after_release_stays_clear() -> None:
    """Idempotence: the release is a fact about the evidence, not a consumed token.

    Each pass re-reads verdicts and timeline through :func:`arm_auto_merge` (the
    planner suppresses a repeat arm on an already-armed node; that half is pinned
    by ``test_planner_second_scan_repeats_no_action``).
    """
    first = automerge_guard.arm_auto_merge("o/r", 1, runner=_guard_gh(removal_at=_ago(3), pass_at=_ago(1)))
    second = automerge_guard.arm_auto_merge("o/r", 1, runner=_guard_gh(removal_at=_ago(3), pass_at=_ago(1)))
    assert first.armed is True, first.detail
    assert second.armed is True, second.detail


# ---------------------------------------------------------------------------
# 3. The planner sees GraphQL-shaped verdict surfaces (no [bot] suffix)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("login", "family"),
    [
        (CLAUDE_BOT, "claude"),
        (CLAUDE_GRAPHQL, "claude"),
        ("d-sorgcodexagent", "codex"),
        ("d-sorggeneralagent", "fleet"),
        ("d-sorg-runner-dashboard", ""),
        ("d-sorg-runner-dashboard[bot]", ""),
        ("dieterolson", ""),
        ("someone-external", ""),
    ],
)
def test_login_provider_resolves_both_api_shapes(login: str, family: str) -> None:
    """The same bot account is ``name[bot]`` on REST and bare ``name`` on GraphQL."""
    assert _login_provider(login) == family


def _graphql_node(
    number: int,
    *,
    removal_at: str,
    review_at: str = "",
    queued: bool = False,
    armed: bool = False,
    comment_nodes: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """A ``OPEN_PRS_QUERY`` node: codex author, one manual removal, optional bare-login approve."""
    node = _open_pr_node(number, paths=["docs/readme.md"])
    node["headRefOid"] = HEAD
    node["author"] = {"login": "d-sorgcodexagent"}
    node["commits"] = {
        "nodes": [
            {
                "commit": {
                    "statusCheckRollup": {"state": "SUCCESS"},
                    "committedDate": _ago(10),
                }
            }
        ]
    }
    node["timelineItems"] = {"nodes": [{"createdAt": removal_at, "reason": "MANUAL"}]}
    review_nodes: list[dict[str, Any]] = []
    if review_at:
        review_nodes = [
            {
                "state": "APPROVED",
                "submittedAt": review_at,
                "author": {"login": CLAUDE_GRAPHQL},
                "commit": {"oid": HEAD},
                "body": _marker_body(HEAD),
            }
        ]
    node["reviews"] = {"nodes": review_nodes}
    node["comments"] = {"nodes": list(comment_nodes)}
    if armed:
        node["autoMergeRequest"] = {"enabledAt": removal_at}
    if queued:
        node["mergeQueueEntry"] = {"position": 1}
    return node


def _plan(nodes: Sequence[dict[str, Any]]) -> tuple[list, list]:
    arms, _skips, backoff = plan_repo_pass(
        REPO,
        list(nodes),
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=[],
        now=LIVE_CLOCK,
    )
    assert backoff is False
    disarms = plan_repo_disarms(
        REPO,
        list(nodes),
        skip_list=frozenset(),
        holds=(),
        live=False,
        review_passes=[],
    )
    return arms, disarms


def test_planner_arms_after_graphql_shaped_pass_postdates_the_removal() -> None:
    """RD#4807 replay: the bare-login approval at head must lift the planner's hold."""
    node = _graphql_node(4807, removal_at=_ago(3), review_at=_ago(1))
    arms, disarms = _plan([node])
    assert [action.pr_number for action in arms] == [4807]
    assert disarms == []


def test_planner_stops_disarming_a_superseded_removal() -> None:
    """UD#16080 replay: queued + armed, stale removal, newer approval -> no disarm."""
    node = _graphql_node(16080, removal_at=_ago(6), review_at=_ago(4), queued=True, armed=True)
    arms, disarms = _plan([node])
    assert arms == []
    assert disarms == [], "the 16:46Z pass executed exactly this disarm"


def test_planner_releases_only_the_pr_whose_head_was_approved() -> None:
    """Bob's shared-commit control on the planner: B keeps its own hold."""
    node_a = _graphql_node(4807, removal_at=_ago(3), review_at=_ago(1))
    node_b = _graphql_node(4813, removal_at=_ago(3))
    arms, _disarms = _plan([node_a, node_b])
    assert [action.pr_number for action in arms] == [4807]


def test_planner_second_scan_repeats_no_action() -> None:
    """After the re-arm lands, the same evidence plans neither arm nor disarm."""
    armed_node = _graphql_node(4807, removal_at=_ago(3), review_at=_ago(1), queued=True, armed=True)
    arms, disarms = _plan([armed_node])
    assert arms == []
    assert disarms == []


def test_planner_owner_unarmed_note_holds_across_the_pass() -> None:
    """The owner veto is not superseded by a reviewer's PASS (#4831 postcondition)."""
    node = _graphql_node(
        4807,
        removal_at=_ago(3),
        review_at=_ago(1),
        comment_nodes=[
            {
                "createdAt": _ago(0.5),
                "author": {"login": "dieterolson"},
                "body": "deliberately unarmed",
            }
        ],
    )
    arms, disarms = _plan([node])
    assert arms == []
    assert disarms == []
