"""RD #5032: an unresolved manual dequeue blocks admission on an unchanged head.

The #6012 live loop is the motivation. GitHub's REST ``issues/N/timeline`` reports
``reason: null`` for a ``removed_from_merge_queue`` event, so the guard's reason
predicate treated the removal as if it had never happened; the shepherd's GraphQL
planner saw the populated ``reason`` (``manual``), reported ``manual_dequeue``, and
the two components ping-ponged the same unchanged head in and out of the queue.

The fix under test has three obligations, each replayed through a public seam:

A. Guarded CLI (``arm_auto_merge`` / ``enqueue_stalled_pr``) — a blank REST
   reason is a manual dequeue; a guard-hygiene marker note does not launder one.
B. Shepherd planner (``plan_repo_pass``) — the same removal suppresses the arm
   even though the guard's audit note is the newest timeline row.
C. Direct admission (``safe_arm_pr.main --arm``) — the entrypoint that event
   automation actually calls inherits the same refusal and never enqueues.

Legitimate releases stay: a newer commit, a PASS posted *after* an attributed
removal, an owner release, and an authorized retry.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts import automerge_guard
from tests.test_automerge_guard import HEAD_DATE, HEAD_SHA, FakeGh, _independent_pass_comment
from tests.unit.test_automerge_guard_admission_veto_4972 import CLAUDE_BOT, GUARD_BOT, _pass_review
from tests.unit.test_automerge_guard_queue_hygiene_4784 import _QueueCleanGh, _QueueTimelineGh
from tests.unit.test_merge_shepherd_hygiene_dequeue_4831 import (
    UD,
    UD_DEQUEUE,
    UD_HEAD,
    UD_HEAD_AT,
    UD_NOTE,
    UD_PASS,
    _approval,
    _comment,
    _hygiene_body,
    _node,
    _plan,
    _removal,
)
from tests.unit.test_safe_arm_pr_4919 import REPO, safe_arm_pr

pytestmark = pytest.mark.unit

AUTHOR_LABEL = "agent-model:codex-desk-001"
STAMP = "%Y-%m-%dT%H:%M:%SZ"
#: The supersession stamp is TTL-checked against the wall clock, so queue events
#: are replayed relative to now rather than at a frozen calendar date.
_NOW = datetime.now(UTC)


def _ago(hours: float) -> str:
    """A UTC stamp ``hours`` before the suite's clock (within the 72 h PASS TTL)."""
    return (_NOW - timedelta(hours=hours)).strftime(STAMP)


BLANK_REMOVAL = _ago(3)
MARKER_AT = (datetime.now(UTC) - timedelta(hours=3) + timedelta(seconds=20)).strftime(STAMP)


def _blank_removal_fake(*, pass_at: str = "", **kw: Any) -> FakeGh:
    """REST shape from #6012: a removal row whose ``reason`` came back null."""
    return _QueueTimelineGh(
        queue_events=[(BLANK_REMOVAL, "removed_from_merge_queue", "", "")],
        issue_comments=[_independent_pass_comment()],
        reviews=[_pass_review(CLAUDE_BOT, pass_at or _ago(1))],
        labels=[AUTHOR_LABEL],
        head_date=HEAD_DATE,
        **kw,
    )


# ---------------------------------------------------------------------------
# A. Guarded CLI: the REST reason is blank, so the guard must infer the dequeue
# ---------------------------------------------------------------------------


def test_arm_refused_for_a_blank_rest_reason_on_the_unchanged_head() -> None:
    """#6012 replay: PASS at 08:00, untagged removal at 07:00, still no admission."""
    fake = _blank_removal_fake()
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "re-queue suppressed" in result.detail
    assert "manual_dequeue_without_authorization" in result.detail
    assert fake.armed is False, "a blank-reason dequeue must never reach `gh pr merge --auto`"


def test_enqueue_seam_refused_for_the_same_blank_reason_removal() -> None:
    """The #2018 re-enqueue seam shares the gate: zero ``enqueuePullRequest`` calls."""
    fake = _QueueCleanGh(
        queue_events=[(BLANK_REMOVAL, "removed_from_merge_queue", "", "")],
        issue_comments=[_independent_pass_comment()],
        reviews=[_pass_review(CLAUDE_BOT, _ago(1))],
        labels=[AUTHOR_LABEL],
        head_date=HEAD_DATE,
    )
    result = automerge_guard.enqueue_stalled_pr("o/r", 7, runner=fake)
    assert result.armed is False
    assert "re-queue suppressed" in result.detail
    enqueue_calls = [call for call in fake.calls if "enqueuePullRequest" in " ".join(call)]
    assert enqueue_calls == []


def test_guard_hygiene_marker_does_not_launder_a_dequeue_after_the_pass() -> None:
    """A guard's own ``<!-- automerge-guard:dequeue -->`` note is an audit row, not a release."""
    fake = _QueueTimelineGh(
        queue_events=[(BLANK_REMOVAL, "removed_from_merge_queue", "manual", GUARD_BOT)],
        reviews=[_pass_review(CLAUDE_BOT, _ago(1))],
        issue_comments=[
            {
                "created_at": MARKER_AT,
                "body": automerge_guard.GUARD_DEQUEUE_MARKER,
                "user": {"login": GUARD_BOT},
            }
        ],
        labels=[AUTHOR_LABEL],
        head_date=HEAD_DATE,
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "manual_dequeue_without_authorization" in result.detail
    assert fake.armed is False


def test_arm_still_proceeds_when_the_pass_postdates_the_attributed_removal() -> None:
    """RD#4807 stays green: the reviewer who withdrew the head is the one who approved it."""
    fake = _QueueTimelineGh(
        queue_events=[(_ago(3), "removed_from_merge_queue", "manual", CLAUDE_BOT)],
        reviews=[_pass_review(CLAUDE_BOT, _ago(1))],
        labels=[AUTHOR_LABEL],
        head_date=HEAD_DATE,
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail


# ---------------------------------------------------------------------------
# B. Shepherd planner: GraphQL removals, including blank reasons, count
# ---------------------------------------------------------------------------


def test_planner_blocks_guard_hygiene_dequeue_after_the_pass() -> None:
    """UD#16080 shape: PASS 16:40:05Z, guard dequeue 16:51:35Z, note 16:51:37Z."""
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


def test_planner_blocks_a_blank_reason_removal_even_with_a_newer_pass() -> None:
    """An unattributed removal is nobody's question to answer; no PASS releases it (#4778)."""
    node = _node(
        16080,
        repo_head=UD_HEAD,
        head_at=UD_HEAD_AT,
        removals=[_removal("2026-12-01T16:35:00Z", reason="")],
        comments=[],
        reviews=[_approval(UD_PASS, UD_HEAD)],
    )
    arms, skips = _plan(UD, node)
    assert arms == []
    assert {"repo": UD, "pr": 16080, "reason": "manual_dequeue"} in skips


def test_planner_arms_when_the_removal_predates_the_current_head() -> None:
    """A removal before the head commit is history, not an open veto."""
    node = _node(
        16080,
        repo_head=UD_HEAD,
        head_at=UD_HEAD_AT,
        removals=[_removal("2026-11-29T10:00:00Z", reason="")],
        comments=[],
        reviews=[_approval(UD_PASS, UD_HEAD)],
    )
    arms, skips = _plan(UD, node)
    assert [action.pr_number for action in arms] == [16080]
    assert skips == []


# ---------------------------------------------------------------------------
# C. Direct admission: the event-driven entrypoint inherits the refusal
# ---------------------------------------------------------------------------


def test_safe_arm_pr_direct_entrypoint_refuses_and_never_enqueues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``safe_arm_pr --arm`` is what automation calls; a blank-reason removal stops it."""
    fake = _blank_removal_fake()
    monkeypatch.setattr(safe_arm_pr, "_load_guard", lambda: automerge_guard)
    monkeypatch.setattr(automerge_guard, "check_token_identity", lambda **_kwargs: True)
    monkeypatch.setattr(automerge_guard, "_import_arm_cap_module", lambda: None)
    monkeypatch.setattr(automerge_guard, "_default_runner", fake)

    code = safe_arm_pr.main([REPO, "1", "--arm", "--match-head-commit", HEAD_SHA, "--event-id", "evt-5032"])

    assert code == 1
    assert fake.armed is False, "the direct entrypoint must not arm past the veto"
    assert [call for call in fake.calls if "enqueuePullRequest" in " ".join(call)] == []
