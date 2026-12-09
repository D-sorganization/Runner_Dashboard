"""RD #4972: an unchanged head must not re-enter the merge queue past a standing veto.

The Dots Barb Dec 6 audit found merge-queue admissions on an unchanged head after a
reviewer had pulled the PR out of the queue by hand. The #4678 re-queue gate releases
that manual dequeue for *any* newer independent exact-head PASS (#4831), but
RD#4807's release existed because the reviewer who withdrew the PR came back and
approved it. When a *different* reviewer's PASS supersedes the dequeue, nobody has
answered the objector: the head is unchanged, the veto is unresolved, and #4778's rule
("another reviewer's approval answers nothing") forbids the admission.

Replays run through the guard's public seams — :func:`arm_auto_merge`,
:func:`enqueue_stalled_pr` and :func:`requeue_suppression_reason` — with the timeline
actor named the way ``gh api repos/…/issues/N/timeline`` reports it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts import automerge_guard
from tests.test_automerge_guard import HEAD_SHA, FakeGh
from tests.unit.test_automerge_guard_queue_hygiene_4784 import _QueueCleanGh, _QueueTimelineGh

pytestmark = pytest.mark.unit

CLAUDE_BOT = "d-sorgclaudeagent[bot]"
GEMINI_BOT = "d-sorggeminiagent[bot]"
GUARD_BOT = "d-sorggeneralagent[bot]"
OWNER = "dieterolson"
AUTHOR_LABEL = "agent-model:gpt-5-codex"

STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _ago(hours: float) -> str:
    """Live-clock stamp: the supersession TTL is measured against ``now``."""
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime(STAMP)


def _pass_review(login: str, at: str) -> dict[str, Any]:
    return {
        "state": "APPROVED",
        "submitted_at": at,
        "user": {"login": login},
        "commit_id": HEAD_SHA,
        "body": (
            "## Independent Exact-Head Acceptance Review (`review-4972` / `gemini-4-neon`)\n\n"
            f"**Head verified:** {HEAD_SHA}\n\n---\n\nPASS @{HEAD_SHA}\n"
        ),
        "html_url": f"https://github.com/o/r/pull/1#pullrequestreview-{at[-6:]}",
    }


def _dequeued_by(actor: str, *, removal_at: str = _ago(3), pass_at: str = _ago(1), **kw: Any) -> FakeGh:
    """Guard read: a manual queue removal filed by ``actor``, then a PASS at the head."""
    return _QueueTimelineGh(
        queue_events=[(removal_at, "removed_from_merge_queue", "manual", actor)],
        reviews=[_pass_review(kw.pop("pass_login", GEMINI_BOT), pass_at)],
        labels=[AUTHOR_LABEL],
        head_date=_ago(150),
        **kw,
    )


# ---------------------------------------------------------------------------
# A. The audited admission: another reviewer's PASS answers nobody's dequeue
# ---------------------------------------------------------------------------


def test_arm_refused_when_a_different_reviewer_passes_over_an_unchanged_dequeue() -> None:
    """Claude dequeued this exact head; Gemini's later PASS cannot re-admit it."""
    fake = _dequeued_by(CLAUDE_BOT)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "re-queue suppressed" in result.detail
    assert "manual_dequeue_without_authorization" in result.detail
    assert fake.armed is False, "a vetoed unchanged head must never reach `gh pr merge --auto`"


def test_enqueue_stalled_pr_refused_over_the_same_dequeue_veto() -> None:
    """The #2018 re-enqueue seam shares the gate: no ``enqueuePullRequest`` past a veto."""
    fake = _QueueCleanGh(
        queue_events=[(_ago(3), "removed_from_merge_queue", "manual", CLAUDE_BOT)],
        reviews=[_pass_review(GEMINI_BOT, _ago(1))],
        labels=[AUTHOR_LABEL],
        head_date=_ago(150),
    )
    result = automerge_guard.enqueue_stalled_pr("o/r", 7, runner=fake)
    assert result.armed is False
    assert "re-queue suppressed" in result.detail
    enqueue_calls = [c for c in fake.calls if "enqueuePullRequest" in " ".join(c)]
    assert enqueue_calls == []


def test_owner_dequeue_is_not_lifted_by_a_reviewer_pass() -> None:
    """An owner pulling the PR out is the strongest veto; no PASS outranks it (#4831 postcondition)."""
    fake = _dequeued_by(OWNER)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False
    assert "manual_dequeue_without_authorization" in result.detail


def test_suppression_helper_names_the_pass_author_as_the_release_key() -> None:
    """DbC on the public seam: the stamp releases only when its login answers the dequeuer."""
    fake = _dequeued_by(CLAUDE_BOT)
    vetoed = automerge_guard.requeue_suppression_reason(
        "o/r", 1, head_sha=HEAD_SHA, runner=fake, superseding_pass_at=_ago(1), pass_author_login=GEMINI_BOT
    )
    assert vetoed == "manual_dequeue_without_authorization"
    released = automerge_guard.requeue_suppression_reason(
        "o/r", 1, head_sha=HEAD_SHA, runner=fake, superseding_pass_at=_ago(1), pass_author_login=CLAUDE_BOT
    )
    assert released == ""


# ---------------------------------------------------------------------------
# B. The shipped releases must not regress
# ---------------------------------------------------------------------------


def test_dequeuer_approving_after_its_own_dequeue_re_admits_the_head() -> None:
    """#4831's intent, verbatim: the guard arms the head *the reviewer* has since approved."""
    fake = _dequeued_by(CLAUDE_BOT, pass_login=CLAUDE_BOT)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail
    assert "re-queue suppressed" not in result.detail


def test_graphql_shaped_dequeuer_login_matches_the_rest_pass_author() -> None:
    """The same App is ``name[bot]`` on REST timeline actors and bare on review payloads."""
    fake = _dequeued_by("d-sorgclaudeagent", pass_login=CLAUDE_BOT)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail


def test_guard_hygiene_dequeue_suppresses_after_another_reviewers_pass() -> None:
    """A marked guard dequeue is still a removal: another reviewer's PASS cannot answer it.

    RD#5032 supersedes the hygiene exemption: the ``<!-- automerge-guard:dequeue -->``
    note records the guard's own removal, it does not dispose of it. Only the App that
    dequeued the head, an owner release, a newer commit, or an authorized retry reopens
    admission (#4778: another reviewer's approval answers nothing).
    """
    removal_at = _ago(3)
    marker_at = (datetime.strptime(removal_at, STAMP).replace(tzinfo=UTC) + timedelta(seconds=45)).strftime(STAMP)
    fake = _dequeued_by(
        GUARD_BOT,
        removal_at=removal_at,
        issue_comments=[
            {"created_at": marker_at, "body": automerge_guard.GUARD_DEQUEUE_MARKER, "user": {"login": GUARD_BOT}}
        ],
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "manual_dequeue_without_authorization" in result.detail
    assert fake.armed is False


def test_actorless_removal_shape_keeps_the_shipped_supersession() -> None:
    """Older fixtures and API shapes name no actor; the stamp must keep releasing (#4831 replay)."""
    fake = _QueueTimelineGh(
        queue_events=[(_ago(3), "removed_from_merge_queue", "manual")],
        reviews=[_pass_review(GEMINI_BOT, _ago(1))],
        labels=[AUTHOR_LABEL],
        head_date=_ago(150),
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail


def test_stamp_without_a_named_pass_author_keeps_the_shipped_release() -> None:
    """Public-helper compatibility: an unattributed stamp behaves exactly as it does today."""
    fake = _dequeued_by(CLAUDE_BOT)
    reason = automerge_guard.requeue_suppression_reason(
        "o/r", 1, head_sha=HEAD_SHA, runner=fake, superseding_pass_at=_ago(1)
    )
    assert reason == ""


# ---------------------------------------------------------------------------
# C. The verdict carries the PASS author's login to the gate
# ---------------------------------------------------------------------------


def test_evaluate_hold_exposes_the_certified_pass_author() -> None:
    fake = _dequeued_by(CLAUDE_BOT)
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is False
    assert verdict.pass_head_sha == HEAD_SHA
    assert verdict.pass_author_login == GEMINI_BOT


def test_pass_author_login_is_empty_without_a_certified_pass() -> None:
    fake = FakeGh(labels=[AUTHOR_LABEL])
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.pass_author_login == ""


# ---------------------------------------------------------------------------
# D. #4970 fragment cleanup
# ---------------------------------------------------------------------------


def test_repo_naming_fragment_is_keyed_to_its_own_issue() -> None:
    """PR #4970 shipped its fragment as changes/4969-…; collate would DL it under the wrong issue."""
    root = Path(__file__).resolve().parents[2] / "changes"
    assert not (root / "4969-rd-repo-naming-cleanup.md").exists()
    fragment = root / "4970-rd-repo-naming-cleanup.md"
    assert fragment.exists()
    lines: Sequence[str] = fragment.read_text(encoding="utf-8").splitlines()
    assert any(line.strip() == "issue: 4970" for line in lines), lines
