"""RD#4784 queue hygiene on the guard's dequeue and arm seams.

Two gates from the Duet Barb effectiveness audit (owner-approved 2026-11-29):

1. No silent ``dequeuePullRequest``: every programmatic dequeue must carry a
   reason, and once the read-back proves the PR left the queue, the guard posts
   that reason as a comment (92 of 122 manual dequeues were unlogged).
2. ``#4678`` unchanged-head suppression must gate every arm/re-queue caller
   (``arm_auto_merge`` and ``enqueue_stalled_pr``), not only merge-shepherd:
   Codex/automation re-queued unchanged heads 106 of 155 times past it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from scripts import automerge_guard
from tests.test_automerge_guard import HEAD_SHA, CleanGh, FakeGh, _completed
from tests.unit.test_automerge_guard_dequeue_replay_4746 import HEAD as QUEUED_HEAD
from tests.unit.test_automerge_guard_dequeue_replay_4746 import PR, REPO, MergeQueueGh

pytestmark = pytest.mark.unit

# Phrases in backend/coordination/merge_shepherd.py whose presence in a comment
# marks it as a suppression event. The guard's own reason log must never read
# as one of them, or every guard dequeue would suppress the next legitimate arm.
_SUPPRESSION_PHRASES = (
    "manual dequeue",
    "dequeued and disarmed",
    "dequeued, disarmed",
    "deterministic failure",
    "determinism failure",
    "unarmed per owner direction",
    "deliberately unarmed",
    "not armed; not merged",
)


def _comment(created_at: str, body: str, login: str = "some-reviewer") -> dict[str, Any]:
    return {"created_at": created_at, "body": body, "user": {"login": login}}


def _manual_dequeue_comments() -> list[dict[str, Any]]:
    return [_comment("2026-08-14T10:00:00Z", "dequeued and disarmed pending review")]


def _dequeue_marks(fake: MergeQueueGh) -> list[str]:
    return [body for body in fake.comments_posted if automerge_guard.GUARD_DEQUEUE_MARKER in body]


# --------------------------------------------------------------------------
# 1. The dequeue reason is required and logged
# --------------------------------------------------------------------------


def test_dequeue_route_refuses_without_a_reason() -> None:
    """No silent dequeuePullRequest: an empty reason never reaches GitHub (#4784)."""
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True)
    disarmed, error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True)
    assert disarmed is False
    assert not fake.mutation_calls("dequeuePullRequest"), "the mutation must not run without a logged reason"
    assert "reason" in error.lower()


def test_dequeue_with_a_reason_posts_the_logged_comment() -> None:
    """A verified dequeue is auditable: the guard logs the reason on the PR."""
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True)
    disarmed, error = automerge_guard._try_disarm_routes(
        REPO, PR, fake, queue_expected=True, reason="reviewer hold: `blocked` label"
    )
    assert disarmed is True, error
    assert fake.in_queue is False
    marks = _dequeue_marks(fake)
    assert marks, f"no dequeue reason comment was posted: {fake.comments_posted}"
    assert "reviewer hold: `blocked` label" in marks[0]


def test_guard_dequeue_marker_never_reads_as_a_suppression_event() -> None:
    """The reason log is a record, not a new hold: none of the shepherd phrases may appear."""
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True)
    automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    marks = _dequeue_marks(fake)
    assert marks
    lowered = marks[0].lower()
    tripped = [phrase for phrase in _SUPPRESSION_PHRASES if phrase in lowered]
    assert not tripped, f"dequeue marker would trigger #4678 suppression: {tripped}"


def test_unverified_dequeue_posts_no_reason_comment() -> None:
    """GitHub accepted the mutation but the entry stayed: nothing was proven, nothing logged."""
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True, dequeue_works=False)
    disarmed, _error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert disarmed is False
    assert fake.comments_posted == []


def test_disarm_if_held_logs_the_dequeue_reason() -> None:
    """The hold verdict itself is the logged reason on the guard's hold path."""
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True, labels=["do-not-merge"])
    verdict = automerge_guard.disarm_if_held(REPO, PR, runner=fake)
    assert verdict.held is True
    marks = _dequeue_marks(fake)
    assert marks, "a queue entry the guard removed must carry its reason"
    assert "do-not-merge" in marks[0]


def test_disarm_for_shepherd_logs_the_queue_removal_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shepherd's detail (not a hold label) is the logged reason on its own path."""
    monkeypatch.setattr(automerge_guard, "check_token_identity", lambda **kw: True)
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True)
    _before, after, _verdict = automerge_guard.disarm_for_shepherd(
        REPO,
        PR,
        detail="deterministic_merge_group",
        head_sha=QUEUED_HEAD,
        revalidate=lambda: True,
        runner=fake,
    )
    assert automerge_guard.disposition_cleared(after)
    marks = _dequeue_marks(fake)
    assert marks
    assert "deterministic_merge_group" in marks[0]


# --------------------------------------------------------------------------
# 2. #4678 suppression gates every arm/re-queue caller
# --------------------------------------------------------------------------


class _QueueTimelineGh(FakeGh):
    """FakeGh whose timeline also replays merge-queue events and records comment POSTs."""

    def __init__(self, *, queue_events: Sequence[tuple[str, str, str]] = (), **kw: Any) -> None:
        super().__init__(**kw)
        self.queue_events = list(queue_events)
        self.comments_posted: list[str] = []

    def _intercept(self, argv: list[str]) -> Any:
        joined = " ".join(argv)
        if "POST" in argv and "/issues/" in joined and "/comments" in joined:
            self.calls.append(argv)
            body = next((argv[i + 1] for i, p in enumerate(argv) if p == "-f" and i + 1 < len(argv)), "")
            self.comments_posted.append(body)
            return _completed(stdout="{}")
        if "/timeline" in joined and "merge_queue" in joined:
            self.calls.append(argv)
            return _completed("\n".join("\t".join(row) for row in self.queue_events))
        return None

    def __call__(self, cmd: Sequence[str]) -> Any:
        argv = list(cmd)
        handled = self._intercept(argv)
        if handled is not None:
            return handled
        return super().__call__(cmd)


class _QueueCleanGh(CleanGh):
    """CleanGh (merge-queue base) that also replays queue removals and records POSTs."""

    def __init__(self, *, queue_events: Sequence[tuple[str, str, str]] = (), **kw: Any) -> None:
        super().__init__(queue=True, **kw)
        self.queue_events = list(queue_events)
        self.comments_posted: list[str] = []

    def __call__(self, cmd: Sequence[str]) -> Any:
        argv = list(cmd)
        handler = _QueueTimelineGh._intercept(self, argv)
        if handler is not None:
            return handler
        return super().__call__(cmd)


def test_arm_refused_after_unauthorized_manual_dequeue_on_unchanged_head() -> None:
    """The audited class: a hand-dequeued head re-armed by automation past #4678."""
    fake = _QueueTimelineGh(issue_comments=_manual_dequeue_comments(), queue_events=())
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False
    assert "re-queue suppressed" in result.detail
    assert "manual_dequeue_without_authorization" in result.detail
    assert fake.armed is False, "a suppressed head must never reach `gh pr merge --auto`"


def test_arm_refused_on_queue_removal_reason_without_any_comment() -> None:
    """A ``dequeued`` removal event on the unchanged head suppresses even with no note."""
    fake = _QueueTimelineGh(
        queue_events=[("2026-08-14T10:00:00Z", "removed_from_merge_queue", "dequeued")],
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False
    assert "re-queue suppressed" in result.detail


def test_arm_refused_on_head_anchored_deterministic_failure_note() -> None:
    fake = _QueueTimelineGh(
        issue_comments=[_comment("2026-08-14T10:00:00Z", f"deterministic failure on head {HEAD_SHA} in merge_group")],
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False
    assert "deterministic_failure_unchanged_head" in result.detail


def test_deterministic_note_naming_another_head_does_not_suppress() -> None:
    fake = _QueueTimelineGh(issue_comments=[_comment("2026-08-14T10:00:00Z", "deterministic failure on head deadbeef")])
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True


def test_owner_retry_after_the_dequeue_lifts_the_suppression() -> None:
    """The canonical #4678 lift: an owner authorized-retry newer than the incident."""
    comments = _manual_dequeue_comments() + [
        _comment("2026-08-14T12:00:00Z", "Authorized retry: transient runner loss verified", "dieterolson")
    ]
    fake = _QueueTimelineGh(issue_comments=comments)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True


def test_dequeue_before_the_head_arrived_does_not_suppress_a_new_push() -> None:
    fake = _QueueTimelineGh(
        issue_comments=[_comment("2026-08-01T10:00:00Z", "dequeued and disarmed pending review")],
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True


def test_unreadable_suppression_evidence_fails_open_like_the_arm_cap() -> None:
    """Never worse than before #4784: an unread head-arrival read must not block the arm."""

    class _ArrivalUnreadable(_QueueTimelineGh):
        def __call__(self, cmd: Sequence[str]) -> Any:
            argv = list(cmd)
            if "/check-suites" in " ".join(argv):
                self.calls.append(argv)
                return _completed(returncode=1, stderr="HTTP 502")
            return super().__call__(argv)

    fake = _ArrivalUnreadable(issue_comments=_manual_dequeue_comments())
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True


def test_enqueue_stalled_pr_refuses_a_suppressed_unchanged_head() -> None:
    """requeue_stalled_merges reaches the queue only through this seam (#2018 -> #4784)."""
    fake = _QueueCleanGh(
        queue_events=[("2026-08-14T10:00:00Z", "removed_from_merge_queue", "dequeued")],
        issue_comments=_manual_dequeue_comments(),
    )
    result = automerge_guard.enqueue_stalled_pr("o/r", 7, runner=fake)
    assert result.armed is False
    assert "re-queue suppressed" in result.detail
    enqueue_calls = [c for c in fake.calls if "enqueuePullRequest" in " ".join(c)]
    assert enqueue_calls == []


def test_arm_proceeds_when_the_pr_has_no_queue_history() -> None:
    """A never-queued PR pays the reads but no suppression — today's behaviour stands."""
    fake = _QueueTimelineGh(queue_events=())
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True


def test_suppression_reason_helper_is_the_single_shared_seam() -> None:
    """The public helper is what every caller shares (DbC on its output)."""
    fake = _QueueTimelineGh(issue_comments=_manual_dequeue_comments())
    reason = automerge_guard.requeue_suppression_reason("o/r", 1, head_sha=HEAD_SHA, runner=fake)
    assert reason == "manual_dequeue_without_authorization"
    clean = _QueueTimelineGh(queue_events=())
    assert automerge_guard.requeue_suppression_reason("o/r", 1, head_sha=HEAD_SHA, runner=clean) == ""


def test_arm_cli_reports_suppression_as_not_armed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghs_" + "A" * 36)
    monkeypatch.setattr(automerge_guard, "_import_arm_cap_module", lambda: None)
    fake = _QueueTimelineGh(issue_comments=_manual_dequeue_comments())
    monkeypatch.setattr(automerge_guard, "_default_runner", fake)
    code = automerge_guard.main(["o/r", "1", "--arm"])
    assert code == 1
    out = capsys.readouterr().out
    assert "NOT armed" in out and "re-queue suppressed" in out
