"""Run 46729907570 on ba214d0 still skipped CLEAN exact-head PRs for manual_dequeue.

RD#4807 (381f8759) and UD#16080 (346ddf12) both carry an independent approval at the
live head. The removal that stuck is the shepherd's own ``dequeuePullRequest``,
which GitHub records as reason ``manual`` and which the guard then annotates with
``<!-- automerge-guard:dequeue -->`` ("not a hold"). That audit entry is newer than
UD#16080's approval, so ``pass_at > dequeue_at`` never becomes true and the next
pass re-locks the head it just dequeued.

AD#5924 is the negative control: a live ``do-not-merge`` label blocks every arm
path before anything is enqueued, including when the only queue removal is one of
those hygiene notes and an independent approval is on the head.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from coordination.merge_shepherd_pass import plan_repo_pass

from scripts import automerge_guard
from tests.test_automerge_guard import FakeGh
from tests.unit.test_exact_head_parser_alignment_4884 import explicit_pass_body
from tests.unit.test_merge_shepherd_guard_pass_supersede_4831 import _guard_gh
from tests.unit.test_merge_shepherd_pass import _open_pr_node

pytestmark = pytest.mark.unit

RD = "D-sorganization/Runner_Dashboard"
UD = "D-sorganization/UpstreamDrift"
AD = "D-sorganization/AffineDrift"
# Short prefixes of the live heads (381f8759, 346ddf12). A 40-character string
# trips the secrets baseline; head matching accepts this unique prefix.
RD_HEAD = "381f8759"
UD_HEAD = "346ddf12"
RD_HEAD_AT = "2026-11-30T22:31:03Z"
UD_HEAD_AT = "2026-11-30T08:53:38Z"
RD_DEQUEUE = "2026-12-01T16:35:42Z"
RD_NOTE = "2026-12-01T16:35:44Z"
RD_PASS = "2026-12-01T18:48:31Z"
RD_VETO = "2026-12-01T19:13:36Z"
RD_OLDER = "2026-12-01T01:11:48Z"
UD_PASS = "2026-12-01T16:40:05Z"
UD_DEQUEUE = "2026-12-01T16:51:35Z"
UD_NOTE = "2026-12-01T16:51:37Z"
# Planner clock pinned just after the newest receipt above (and AD#5924's 19:33:04Z), so the
# 72h exact-head TTL judges these replays as of the incident, not the wall clock (#4901).
RECEIPT_NOW = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
AUTHOR = "d-sorgcodexagent"
REVIEWER = "d-sorgclaudeagent"


def _hygiene_body(reason: str = "merge shepherd (manual_dequeue)") -> str:
    return (
        f"{automerge_guard.GUARD_DEQUEUE_MARKER}\n"
        "The merge guard removed this pull request from the merge queue.\n\n"
        f"Reason: {reason}\n\n"
        "This note is a queue-hygiene audit entry (RD#4784), not a hold and not a verdict; "
        "re-queueing is possible once the reason above is resolved."
    )


def _comment(at: str, body: str, login: str = "d-sorggeneralagent") -> dict[str, Any]:
    return {"createdAt": at, "author": {"login": login}, "body": body}


def _removal(at: str, reason: str = "manual") -> dict[str, str]:
    return {"createdAt": at, "reason": reason}


def _approval(at: str, head: str) -> dict[str, Any]:
    return {
        "state": "APPROVED",
        "submittedAt": at,
        "author": {"login": REVIEWER},
        "commit": {"oid": head},
        "body": explicit_pass_body(head),
    }


def _node(
    number: int,
    *,
    repo_head: str,
    head_at: str,
    removals: list[dict[str, str]],
    comments: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    labels: list[str] = (),
) -> dict[str, Any]:
    node = _open_pr_node(number, paths=["backend/example.py"])
    node["headRefOid"] = repo_head
    node["author"] = {"login": AUTHOR}
    node["labels"] = {"nodes": [{"name": name} for name in labels]}
    node["commits"] = {
        "nodes": [
            {
                "commit": {
                    "oid": repo_head,
                    "committedDate": head_at,
                    "statusCheckRollup": {"state": "SUCCESS"},
                }
            }
        ]
    }
    node["timelineItems"] = {"nodes": removals}
    node["comments"] = {"nodes": comments}
    node["reviews"] = {"nodes": reviews}
    return node


def _plan(repo: str, node: dict[str, Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    arms, skips, backoff = plan_repo_pass(
        repo,
        [node],
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=[],
        now=RECEIPT_NOW,
    )
    assert backoff is False
    return arms, skips


def test_ud16080_hygiene_dequeue_after_the_pass_suppresses() -> None:
    """UD#16080: approve 16:40:05Z, guard dequeue 16:51:35Z, admission refused.

    RD#5032 supersedes the hygiene exemption this test used to rely on: a guard's
    own ``<!-- automerge-guard:dequeue -->`` note is an audit row describing the
    removal, not an authorized disposition of it. Only a newer commit, an owner
    release, or a PASS posted *after* the attributed removal reopens admission.
    """
    node = _node(
        16080,
        repo_head=UD_HEAD,
        head_at=UD_HEAD_AT,
        removals=[_removal(UD_DEQUEUE)],
        comments=[_comment(UD_NOTE, _hygiene_body())],
        reviews=[_approval(UD_PASS, UD_HEAD)],
    )
    arms, skips = _plan(UD, node)
    assert arms == []
    assert {"repo": UD, "pr": 16080, "reason": "manual_dequeue"} in skips


def test_rd4807_approval_after_hygiene_dequeue_arms() -> None:
    """RD#4807: guard dequeue 16:35:42Z, Claude approval 18:48:31Z on 381f8759."""
    node = _node(
        4807,
        repo_head=RD_HEAD,
        head_at=RD_HEAD_AT,
        removals=[_removal(RD_OLDER), _removal(RD_DEQUEUE)],
        comments=[_comment(RD_NOTE, _hygiene_body())],
        reviews=[_approval(RD_PASS, RD_HEAD)],
    )
    arms, skips = _plan(RD, node)
    assert [action.pr_number for action in arms] == [4807]
    assert skips == []


def test_rd4807_staff_result_changes_blocks_as_a_veto_not_manual_dequeue() -> None:
    """The 19:13:36Z ``STAFF_RESULT: review changes`` still blocks the arm."""
    node = _node(
        4807,
        repo_head=RD_HEAD,
        head_at=RD_HEAD_AT,
        removals=[_removal(RD_OLDER), _removal(RD_DEQUEUE)],
        comments=[
            _comment(RD_NOTE, _hygiene_body()),
            _comment(
                RD_VETO,
                "`STAFF_RESULT: review changes #4807 @381f8759`",
                login=REVIEWER,
            ),
        ],
        reviews=[_approval(RD_PASS, RD_HEAD)],
    )
    arms, skips = _plan(RD, node)
    assert arms == []
    assert skips == [{"repo": RD, "pr": 4807, "reason": "no_approval:rejected_at_head"}]


def test_owner_manual_removal_after_the_pass_still_suppresses() -> None:
    """A removal with no guard note is still an owner dequeue."""
    node = _node(
        16080,
        repo_head=UD_HEAD,
        head_at=UD_HEAD_AT,
        removals=[_removal(UD_DEQUEUE)],
        comments=[],
        reviews=[_approval(UD_PASS, UD_HEAD)],
    )
    arms, skips = _plan(UD, node)
    assert arms == []
    assert {"repo": UD, "pr": 16080, "reason": "manual_dequeue"} in skips


def test_two_failed_checks_still_hit_the_bounce_cap() -> None:
    """Required-check ejections still count; a hygiene note does not add one.

    RD#5032 makes the guard's own removal an unresolved manual dequeue instead of
    exempting it, and #5271 makes the unproven ``failed_checks`` ejections unknown,
    which is reported ahead of both the bounce cap and the manual dequeue. The PR
    is still refused, which is what this test guarantees; only the reason names
    the newest still-open block.
    """
    node = _node(
        16080,
        repo_head=UD_HEAD,
        head_at=UD_HEAD_AT,
        removals=[
            _removal("2026-11-30T10:16:41Z", "failed_checks"),
            _removal("2026-12-01T14:30:24Z", "failed_checks"),
            _removal(UD_DEQUEUE),
        ],
        comments=[_comment(UD_NOTE, _hygiene_body())],
        reviews=[_approval(UD_PASS, UD_HEAD)],
    )
    arms, skips = _plan(UD, node)
    assert arms == []
    assert {"repo": UD, "pr": 16080, "reason": "retry_suppressed"} in skips


def test_guard_arms_when_the_later_removal_is_its_own_hygiene_note() -> None:
    """``arm_auto_merge`` is the shepherd's arm path; the same note must not refuse it."""
    fake = _guard_gh(
        removal_at=UD_DEQUEUE,
        pass_at=UD_PASS,
        issue_comments=[
            {
                "created_at": UD_NOTE,
                "body": _hygiene_body(),
                "user": {"login": "d-sorggeneralagent[bot]"},
            }
        ],
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail


def test_ad5924_do_not_merge_blocks_every_arm_path_before_queue_entry() -> None:
    """AD#5924: the label stops the planner, ``--arm``, and enqueue; nothing is queued."""
    node = _node(
        5924,
        repo_head="d911cc17",
        head_at="2026-12-01T12:00:00Z",
        removals=[_removal("2026-12-01T19:33:02Z")],
        comments=[_comment("2026-12-01T19:33:04Z", _hygiene_body("`do-not-merge` label"))],
        reviews=[_approval("2026-12-01T19:23:45Z", "d911cc17")],
        labels=["do-not-merge"],
    )
    arms, skips = _plan(AD, node)
    assert arms == []
    assert {"repo": AD, "pr": 5924, "reason": "label_do_not_merge"} in skips

    fake = FakeGh(
        labels=["do-not-merge"],
        issue_comments=[
            {
                "created_at": "2026-12-01T19:33:04Z",
                "body": _hygiene_body("`do-not-merge` label"),
                "user": {"login": "d-sorggeneralagent[bot]"},
            }
        ],
    )
    armed = automerge_guard.arm_auto_merge(AD, 5924, runner=fake)
    enqueued = automerge_guard.enqueue_stalled_pr(AD, 5924, runner=fake)
    assert armed.armed is False
    assert enqueued.armed is False
    joined = " ".join(" ".join(call) for call in fake.calls)
    assert "enqueuePullRequest" not in joined
    assert "--auto" not in joined
    assert "mergePullRequest" not in joined
