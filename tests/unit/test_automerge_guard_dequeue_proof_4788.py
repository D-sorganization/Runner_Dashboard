"""RD#4788: a proven queue exit must not be reported as a failed disarm.

Offline replay of Tools#6192 (``c0442415``, Merge Shepherd job 141523501921, panel
``th_dfe193b1b0f3`` stage 1). The PR was queued, never classically armed and held, so
the guard ran its disarm: ``gh pr merge --disable-auto`` errors on a PR with a null
``autoMergeRequest`` and the legacy ``DELETE …/ccr/auto_merge`` answers ``404`` on every
repo, so both exit codes said "failed" — and the REST 404 overwrote the real
``dequeuePullRequest`` message. The shepherd logged ``disarmed=False exit_code=1`` for a
route whose outcome it had never read.

Contract pinned: **the ``mergeQueueEntry`` read-back is the verdict; a route's exit code
is only an attempt.** A queue entry proven gone is a disarm; an entry that could not be
read, or an arm proven still present, is not.
"""

from __future__ import annotations

import pytest

from scripts import automerge_guard
from tests.unit.test_automerge_guard_dequeue_replay_4746 import PR, REPO, MergeQueueGh

pytestmark = pytest.mark.unit

# What GitHub actually answers for ``disable-auto`` on a PR whose autoMergeRequest is
# null, and for the legacy code-scanning route that no longer exists (#4251).
DISABLE_AUTO_ERROR = "gh: Pull request o/r#7 is not authorized to be merged (HTTP 405)"
CCR_404 = "gh: Not Found (HTTP 404)"
MUTATION_ERROR = "gh: Could not resolve to a Repository with the name 'D-sorganization/Tools'. (HTTP 404)"
REST_DEQUEUE_404 = "gh: Not Found (HTTP 404)"


def _tools_6192(**kw: object) -> MergeQueueGh:
    """Tools#6192 at the moment of the pass: queued, never classically armed, held."""
    kw.setdefault("labels", ["do-not-merge"])
    return MergeQueueGh(auto_merge_on=False, in_queue=True, disable_auto_fails=True, **kw)  # type: ignore[arg-type]


def _dequeue_marks(fake: MergeQueueGh) -> list[str]:
    return [body for body in fake.comments_posted if automerge_guard.GUARD_DEQUEUE_MARKER in body]


# --------------------------------------------------------------------------
# Replay: the queue entry was removed, so the disarm succeeded
# --------------------------------------------------------------------------


def test_proven_queue_exit_is_disarmed_even_when_both_arm_routes_failed() -> None:
    """The #6192 core: a 404 from the arm routes cannot un-prove a null mergeQueueEntry."""
    fake = _tools_6192(disable_auto_error=DISABLE_AUTO_ERROR)
    disarmed, error = automerge_guard._try_disarm_routes(
        REPO, PR, fake, queue_expected=True, reason="reviewer hold: `do-not-merge` label"
    )
    assert disarmed is True, f"a proven queue exit must report disarmed: {error}"
    assert error == ""
    assert fake.in_queue is False


def test_proven_queue_exit_persists_the_attempt_evidence() -> None:
    """#4784's audit trail must survive the route failure that hid the success."""
    fake = _tools_6192(disable_auto_error=DISABLE_AUTO_ERROR)
    automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    marks = _dequeue_marks(fake)
    assert marks, f"verified dequeue logged no reason: {fake.comments_posted}"


def test_disarm_if_held_marks_a_queued_only_pr_it_actually_dequeued() -> None:
    """The held PR must stop reading as held-on-arrival once the queue proves it left."""
    fake = _tools_6192(disable_auto_error=DISABLE_AUTO_ERROR)
    verdict = automerge_guard.disarm_if_held(REPO, PR, runner=fake)
    assert verdict.held is True
    assert fake.in_queue is False
    assert any(automerge_guard.GUARD_DISARM_MARKER in body for body in fake.comments_posted), (
        "a verified dequeue must still post the disarm marker"
    )


def test_disarm_for_shepherd_reports_a_cleared_disposition(monkeypatch: pytest.MonkeyPatch) -> None:
    """The executor path that produced ``disarmed=False exit_code=1`` on Tools#6192."""
    monkeypatch.setattr(automerge_guard, "check_token_identity", lambda **kw: True)
    fake = _tools_6192(disable_auto_error=DISABLE_AUTO_ERROR)
    before, after, _verdict = automerge_guard.disarm_for_shepherd(
        REPO,
        PR,
        detail="rejected_at_head",
        head_sha=fake.pull["head"]["sha"],
        revalidate=lambda: True,
        runner=fake,
    )
    assert before.in_merge_queue is True
    assert before.auto_merge_on is False
    assert automerge_guard.disposition_cleared(after) is True


# --------------------------------------------------------------------------
# The 404 fallback must not overwrite the primary route's error
# --------------------------------------------------------------------------


def test_failed_dequeue_preserves_the_graphql_mutation_error() -> None:
    """Both routes failed: the GraphQL text is the diagnosis and must not be masked."""
    fake = _tools_6192(
        disable_auto_error=CCR_404,
        dequeue_mutation_fails=True,
        mutation_error=MUTATION_ERROR,
        rest_dequeue_works=False,
        rest_dequeue_error=REST_DEQUEUE_404,
    )
    disarmed, error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert disarmed is False, "a dequeue that left the entry in place is not a disarm"
    assert MUTATION_ERROR in error, f"the GraphQL mutation_error was overwritten: {error!r}"
    assert fake.in_queue is True


def test_a_rest_404_alone_is_unconfirmed_until_the_read_back_runs() -> None:
    """``404`` on the fallback means "unconfirmed", never "still queued"."""
    fake = _tools_6192(
        disable_auto_error=CCR_404,
        dequeue_mutation_fails=True,
        mutation_error=REST_DEQUEUE_404,
        rest_dequeue_works=False,
        rest_dequeue_error=REST_DEQUEUE_404,
        queue_leaves_anyway=True,
    )
    disarmed, error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert disarmed is True, f"the read-back proved the entry gone: {error}"


def test_unreadable_read_back_after_a_route_failure_stays_unconfirmed() -> None:
    """Fail closed: no read-back, no success claim (#4547's polarity)."""
    fake = _tools_6192(disable_auto_error=CCR_404, graphql_fails=True, rest_dequeue_works=False)
    disarmed, error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert disarmed is False
    assert error


def test_still_armed_after_leaving_the_queue_is_not_reported_disarmed() -> None:
    """The queue went, but ``auto_merge`` is still set — the PR can be re-enqueued."""
    fake = MergeQueueGh(
        auto_merge_on=True,
        in_queue=True,
        disable_auto_fails=True,
        disable_auto_error=CCR_404,
    )
    disarmed, _error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert fake.in_queue is False, "the dequeue itself still had to run"
    assert disarmed is False, "a PR whose arm read-back is still true is not cleared"


# --------------------------------------------------------------------------
# The caller the issue names: _revoke_rest_arm never looked at the queue
# --------------------------------------------------------------------------


def test_revoke_rest_arm_dequeues_the_entry_the_rest_arm_created() -> None:
    """A REST arm on a merge-queue base enqueues; revoking it must leave the queue too."""
    fake = MergeQueueGh(auto_merge_on=True, in_queue=True)
    message, unresolved = automerge_guard._revoke_rest_arm(REPO, PR, fake)
    assert fake.mutation_calls("dequeuePullRequest"), f"no dequeue was attempted: {message}"
    assert fake.in_queue is False
    assert unresolved is False
    assert message == "auto-merge revoked"


def test_revoke_rest_arm_reports_a_queue_it_cannot_leave() -> None:
    fake = MergeQueueGh(auto_merge_on=True, in_queue=True, dequeue_works=False)
    message, unresolved = automerge_guard._revoke_rest_arm(REPO, PR, fake)
    assert unresolved is True
    assert "revoke FAILED" in message
