"""RD#4746: the guard's disarm must also leave the merge queue, and must prove it.

Offline replay of the recorded production shape (UD#15620 on serving ``848da0d8``,
Merge Shepherd run 46187838328 / job 141111645728, and the UD#15635 / #15983 /
#15986 audit of 2026-11-28):

* ``gh pr merge --disable-auto`` is the GraphQL ``disablePullRequestAutoMerge``
  route and is idempotent when nothing is armed, so on a merge-queue PR with
  ``autoMergeRequest: null`` it answers success and leaves ``mergeQueueEntry``
  in place. ``_try_disarm_routes`` returned ``(True, "")``, the guard logged a
  disarm and posted its marker, and the PR merged anyway.
* the same pass hit a GitHub GraphQL ``unexpected EOF`` with zero executed
  disarms, and an incomplete comment page let a guard-made disarm read as a
  reviewer's (or the reverse), so coverage failure must be fail-closed.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from typing import Any

import pytest

from scripts import automerge_guard
from shared_scripts.independent_exact_head_review import (
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
)

pytestmark = pytest.mark.unit

REPO = "o/r"
PR = 7
HEAD = "aabbccddeeff001122334455667788990011aabb"  # pragma: allowlist secret
ARRIVED = "2026-11-27T09:00:00Z"
EOF_STDERR = 'gh: Post "https://api.github.com/graphql": unexpected EOF'


def _completed(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _verdict_comment(verdict: str, model: str, at: str, sha: str = HEAD) -> dict[str, str]:
    return {
        "user": {"login": RUNNER_DASHBOARD_BOT_LOGIN},
        "body": f"{INDEPENDENT_REVIEW_MARKER} (independent_review / `{model}`)\n{verdict} @{sha}\n",
        "created_at": at,
        "html_url": f"https://github.com/o/r/issues/{PR}#issuecomment-{at[-6:]}",
    }


class MergeQueueGh:
    """Replays one pull request's ``gh`` surface with merge-queue semantics.

    The point of the fake is what ``--disable-auto`` does *not* do: it drops the
    classic arm and leaves the queued entry, exactly as GitHub does.
    """

    def __init__(
        self,
        *,
        auto_merge_on: bool = False,
        in_queue: bool = True,
        node_id: str = "PR_node7",
        labels: Sequence[str] = (),
        comments: Sequence[dict[str, str]] = (),
        reviews: Sequence[dict[str, object]] = (),
        comment_count: int | None = None,
        queue_events: Sequence[str] = ("added_to_merge_queue",),
        disarm_events: Sequence[tuple[str, str]] = (),
        removed_files: Sequence[str] = (),
        dequeue_works: bool = True,
        graphql_fails: bool = False,
        rest_dequeue_works: bool = True,
        probe_returns_id: bool = True,
        disable_auto_fails: bool = False,
        disable_auto_error: str = "",
        dequeue_mutation_fails: bool = False,
        mutation_error: str = "",
        rest_dequeue_error: str = EOF_STDERR,
        queue_leaves_anyway: bool = False,
    ) -> None:
        self.auto_merge_on = auto_merge_on
        self.in_queue = in_queue
        self.node_id = node_id
        self.pull = {
            "draft": False,
            "labels": [{"name": name} for name in labels],
            "body": "",
            "comments": len(comments) if comment_count is None else comment_count,
            "head": {"sha": HEAD, "ref": "feat/x", "repo": {"full_name": REPO}},
            "base": {"ref": "main", "repo": {"full_name": REPO}},
            "node_id": node_id,
        }
        self.issue_comments = list(comments)
        self.reviews = list(reviews)
        self.queue_events = list(queue_events)
        self.disarm_events = list(disarm_events)
        self.removed_files = list(removed_files)
        self.dequeue_works = dequeue_works
        self.graphql_fails = graphql_fails
        self.rest_dequeue_works = rest_dequeue_works
        self.probe_returns_id = probe_returns_id
        self.disable_auto_fails = disable_auto_fails
        self.disable_auto_error = disable_auto_error
        self.dequeue_mutation_fails = dequeue_mutation_fails
        self.mutation_error = mutation_error
        self.rest_dequeue_error = rest_dequeue_error
        self.queue_leaves_anyway = queue_leaves_anyway
        self.calls: list[list[str]] = []
        self.comments_posted: list[str] = []

    def __call__(self, cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(cmd)
        self.calls.append(argv)
        joined = " ".join(argv)
        if argv[:3] == ["gh", "pr", "merge"]:
            if "--disable-auto" in argv:
                if self.disable_auto_fails:
                    return _completed(returncode=1, stderr=self.disable_auto_error)
                self.auto_merge_on = False
                return _completed(stdout="✓ Auto-merge disabled for pull request o/r#7\n")
            return _completed()
        if "graphql" in argv:
            return self._graphql(joined)
        if "POST" in argv and "/issues/" in joined and "/comments" in joined:
            body = next((argv[i + 1] for i, p in enumerate(argv) if p == "-f" and i + 1 < len(argv)), "")
            self.comments_posted.append(body)
            return _completed(stdout="{}")
        if "/ccr/auto_merge" in joined and "DELETE" in joined:
            return _completed(returncode=1, stderr="gh: Not Found (HTTP 404)")
        if "/merge-queue" in joined and "DELETE" in joined:
            rest_ok = self.rest_dequeue_works
            if rest_ok or self.queue_leaves_anyway:
                self.in_queue = False
            return _completed(
                returncode=0 if rest_ok else 1,
                stderr="" if rest_ok else self.rest_dequeue_error,
            )
        if "/issues/" in joined and "/comments" in joined:
            return _completed(stdout=json.dumps(self.issue_comments))
        if "/timeline" in joined:
            if "added_to_merge_queue" in joined:
                return _completed(stdout="\n".join(self._queue_line_events()))
            rows = [f"{stamp}\tauto_merge_disabled\t{actor}" for stamp, actor in self.disarm_events]
            return _completed(stdout="\n".join(rows))
        if "/check-suites" in joined:
            return _completed(stdout=ARRIVED)
        if "/pulls/" in joined and "/files" in joined:
            return _completed(stdout="\n".join(self.removed_files))
        if "/pulls/" in joined and "/commits" in joined:
            return _completed(
                stdout=json.dumps(
                    [
                        {
                            "sha": HEAD,
                            "author": {"login": "d-sorgclaudeagent[bot]"},
                            "commit": {
                                "message": "feat: x",
                                "committer": {"date": "2020-01-01T00:00:00Z"},
                                "tree": {"sha": "e" * 40},
                            },
                            "parents": [],
                        }
                    ]
                )
            )
        if "/pulls/" in joined and "/reviews" in joined:
            return _completed(stdout=json.dumps(self.reviews))
        if "--jq" in argv and ".auto_merge != null" in joined:
            # ``read_merge_disposition`` asks for [state, armed] as TSV (#4821);
            # ``_auto_merge_present`` still settles on the bare boolean alone.
            armed = "true" if self.auto_merge_on else "false"
            return _completed(stdout=f"open\t{armed}" if "@tsv" in joined else armed)
        if "/pulls/" in joined:
            return _completed(stdout=json.dumps(self.pull))
        raise AssertionError(f"unexpected gh call: {joined}")

    def _queue_line_events(self) -> list[str]:
        """Timeline queue events, kept consistent with the live ``in_queue`` state."""
        events = list(self.queue_events)
        if not self.in_queue and (not events or events[-1] == "added_to_merge_queue"):
            events.append("removed_from_merge_queue")
        return events

    def _graphql(self, joined: str) -> subprocess.CompletedProcess[str]:
        if self.graphql_fails:
            return _completed(returncode=1, stderr=EOF_STDERR)
        if "dequeuePullRequest" in joined:
            if self.dequeue_mutation_fails:
                if self.queue_leaves_anyway:
                    self.in_queue = False
                return _completed(returncode=1, stderr=self.mutation_error)
            if not self.dequeue_works:
                return _completed(stdout=json.dumps({"data": {"dequeuePullRequest": {"pullRequest": {"number": PR}}}}))
            self.in_queue = False
            return _completed(stdout=json.dumps({"data": {"dequeuePullRequest": {"pullRequest": {"number": PR}}}}))
        entry = {"position": 1} if self.in_queue else None
        node = {"id": self.node_id if self.probe_returns_id else "", "mergeQueueEntry": entry}
        return _completed(stdout=json.dumps({"data": {"repository": {"pullRequest": node}}}))

    def mutation_calls(self, needle: str) -> list[list[str]]:
        return [c for c in self.calls if "graphql" in c and needle in " ".join(c)]


def _queued_guard(**kw: Any) -> MergeQueueGh:
    """A PR the shepherd wants out of auto-merge: held, queued, never classically armed."""
    kw.setdefault("labels", ["do-not-merge"])
    return MergeQueueGh(auto_merge_on=False, in_queue=True, **kw)


# --------------------------------------------------------------------------
# The dequeue route itself
# --------------------------------------------------------------------------


def test_dequeue_is_attempted_when_auto_merge_request_is_null() -> None:
    """The #4746 defect: an idempotent auto-merge disarm is not a dequeue."""
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True)
    disarmed, error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert fake.mutation_calls("dequeuePullRequest"), f"no dequeuePullRequest was issued: {error}"
    assert disarmed is True
    assert fake.in_queue is False


def test_still_queued_after_the_mutation_is_not_reported_as_disarmed() -> None:
    """``mergeQueueEntry == null`` readback is what licenses the success claim."""
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True, dequeue_works=False)
    disarmed, error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert disarmed is False
    assert "merge queue" in error.lower()


def test_an_unreadable_queue_state_fails_closed() -> None:
    """Job 141111645728's GraphQL EOF must never read as a completed disarm."""
    fake = MergeQueueGh(auto_merge_on=True, in_queue=True, graphql_fails=True, rest_dequeue_works=False)
    disarmed, error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert disarmed is False
    assert error


def test_rest_dequeue_route_is_used_when_graphql_has_no_node_id() -> None:
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True, probe_returns_id=False)
    disarmed, _error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=True, reason="hold applies")
    assert disarmed is True
    assert any("/merge-queue" in " ".join(c) and "DELETE" in c for c in fake.calls)


def test_a_repo_without_a_merge_queue_pays_no_graphql_read() -> None:
    """#4251's cheap no-op path must stay cheap: queue_expected=False means no probe."""
    fake = MergeQueueGh(auto_merge_on=True, in_queue=False)
    disarmed, _error = automerge_guard._try_disarm_routes(REPO, PR, fake, queue_expected=False)
    assert disarmed is True
    assert not any("graphql" in c for c in fake.calls)


def test_the_queue_reads_stay_tiny_graphql() -> None:
    """The bulk snapshot reads are REST; only a single PR may go over GraphQL."""
    from coordination.merge_shepherd_pass import graphql_connection_node_count

    for name in ("DEQUEUE_STATE_QUERY", "DEQUEUE_MUTATION"):
        query = getattr(automerge_guard, name)
        assert "pullRequests(" not in query, f"{name} reads a connection of PRs"
        assert graphql_connection_node_count(query) <= 4, f"{name} is not a tiny query"


# --------------------------------------------------------------------------
# The callers must act on the verified state
# --------------------------------------------------------------------------


def test_disarm_if_held_dequeues_a_queued_only_pr_and_marks_it() -> None:
    fake = _queued_guard()
    verdict = automerge_guard.disarm_if_held(REPO, PR, runner=fake)
    assert verdict.held is True
    assert fake.mutation_calls("dequeuePullRequest")
    assert fake.in_queue is False
    assert any(automerge_guard.GUARD_DISARM_MARKER in body for body in fake.comments_posted)


def test_an_unverified_dequeue_posts_no_disarm_marker() -> None:
    """The marker tells the next pass the hold is gone; it cannot claim a disarm that failed."""
    fake = _queued_guard(dequeue_works=False)
    automerge_guard.disarm_if_held(REPO, PR, runner=fake)
    assert fake.in_queue is True
    assert fake.comments_posted == []


def test_disarm_for_shepherd_reports_the_queue_still_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(automerge_guard, "check_token_identity", lambda **kw: True)
    fake = _queued_guard(dequeue_works=False)
    before, after, _verdict = automerge_guard.disarm_for_shepherd(
        REPO,
        PR,
        detail="rejected_at_head",
        head_sha=HEAD,
        revalidate=lambda: True,
        runner=fake,
    )
    assert before.in_merge_queue is True
    assert automerge_guard.disposition_cleared(after) is False


# --------------------------------------------------------------------------
# Fail-closed coverage: incomplete comment history
# --------------------------------------------------------------------------


def test_incomplete_comment_history_is_held() -> None:
    """Five comments declared, two delivered: the verdict history is not trustworthy."""
    fake = MergeQueueGh(
        in_queue=False,
        queue_events=(),
        comments=(_verdict_comment("PASS", "gpt-99", "2026-11-27T10:00:00Z"),),
        comment_count=5,
    )
    verdict = automerge_guard.evaluate_hold(REPO, PR, runner=fake)
    assert verdict.held is True
    assert "incomplete_comment_history" in verdict.describe()


# --------------------------------------------------------------------------
# Replay (b): conflicting verdicts recorded at the same commit
# --------------------------------------------------------------------------


def test_conflicting_verdicts_at_one_head_stay_blocked() -> None:
    """A later PASS does not retire a FIX-NEEDED that no push has addressed."""
    fake = MergeQueueGh(
        in_queue=True,
        labels=["agent-model:codex"],
        comments=(
            _verdict_comment("FIX-NEEDED", "gpt-99", "2026-11-27T10:00:00Z"),
            _verdict_comment("PASS", "gpt-99", "2026-11-27T12:00:00Z"),
        ),
    )
    verdict = automerge_guard.evaluate_hold(REPO, PR, runner=fake)
    assert verdict.held is True
    assert "conflicting" in verdict.describe().lower()


def test_replay_manual_dequeue_then_requeue_at_the_same_head() -> None:
    """UD#15635#event-37583409554: dequeued by hand, re-enqueued on the same head.

    No push superseded the reviewer, so the hold stands and the guard must take
    the re-queued entry back out and verify it left.
    """
    fake = _queued_guard(
        queue_events=("added_to_merge_queue", "removed_from_merge_queue", "added_to_merge_queue"),
        disarm_events=[("2026-11-27T11:00:00Z", "d-sorg-runner-dashboard[bot]")],
        comments=(_verdict_comment("FIX-NEEDED", "gpt-99", "2026-11-27T10:00:00Z"),),
    )
    verdict = automerge_guard.disarm_if_held(REPO, PR, runner=fake)
    assert verdict.held is True
    assert fake.in_queue is False, "a re-queued entry at an unpushed head must be dequeued again"
    assert fake.mutation_calls("dequeuePullRequest")


def test_replay_conflicting_verdicts_keep_the_pr_dequeued() -> None:
    """Replay (b) end to end: PASS and FIX-NEEDED at one head -> blocked and out of the queue."""
    fake = _queued_guard(
        labels=["agent-model:codex"],
        comments=(
            _verdict_comment("FIX-NEEDED", "gpt-99", "2026-11-27T10:00:00Z"),
            _verdict_comment("PASS", "gpt-99", "2026-11-27T12:00:00Z"),
        ),
    )
    verdict = automerge_guard.disarm_if_held(REPO, PR, runner=fake)
    assert verdict.held is True
    assert fake.in_queue is False
    assert fake.auto_merge_on is False
