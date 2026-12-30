"""RD #5351: the arm tool must not admit a re-queue the merge shepherd will undo.

UpstreamDrift 17200 and 17266 were manually dequeued, re-armed on a retry note the
shepherd does not accept, then removed again. The guard now also asks the shepherd's
own manual-dequeue rule, and the removal note names the releases that rule accepts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from coordination.merge_shepherd import has_deterministic_failure_or_unauthorized_requeue, same_head_ejection_stop
from coordination.merge_shepherd_requeue import suppression_detail

from scripts import automerge_guard
from tests.test_automerge_guard import HEAD_DATE, HEAD_SHA
from tests.unit.test_automerge_guard_admission_veto_4972 import CLAUDE_BOT, _pass_review
from tests.unit.test_automerge_guard_queue_hygiene_4784 import (
    PR,
    QUEUED_HEAD,
    REPO,
    MergeQueueGh,
    _dequeue_marks,
    _QueueTimelineGh,
)
from tests.unit.test_safe_arm_pr_4919 import safe_arm_pr

pytestmark = pytest.mark.unit

_NOW = datetime.now(UTC)
OWNER = "dieterolson"
SHARED_BOT = "d-sorggeneralagent[bot]"


def _ago(hours: float) -> str:
    return (_NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


REMOVED_AT = _ago(3)
RETRY_AT = _ago(2)


def _fake(login: str, body: str, *, reason: str = "", reviews: list[dict[str, Any]] | None = None) -> _QueueTimelineGh:
    """A manual removal answered by one retry note and, by default, a newer PASS."""
    return _QueueTimelineGh(
        queue_events=[(REMOVED_AT, "removed_from_merge_queue", reason, "")],
        issue_comments=[{"created_at": RETRY_AT, "body": body, "user": {"login": login}}],
        reviews=[_pass_review(CLAUDE_BOT, _ago(1)), *(reviews or [])],
        labels=["agent-model:codex-desk-001"],
        head_date=HEAD_DATE,
    )


def _shepherd(login: str, body: str) -> str:
    """The shepherd's verdict on the same evidence."""
    return suppression_detail(
        head_sha=HEAD_SHA,
        head_committed_at=HEAD_DATE,
        removals=[(REMOVED_AT, "")],
        failures=(),
        comments=[(RETRY_AT, login, body)],
        superseding_pass_at=_ago(1),
    )


@pytest.mark.parametrize(
    ("login", "body", "releases"),
    [
        (SHARED_BOT, "Authorized retry for this head.", False),
        (SHARED_BOT, "Requeue authorized.", False),
        ("openbotgit[bot]", "Authorized retry (one time).", False),
        ("openbotgit[bot]", "retry authorized", False),
        (OWNER, "Authorized retry for this head.", False),
        (OWNER, "Requeue authorized.", True),
        (OWNER, "retry authorized", True),
        ("openbot-barb", "retry authorized", True),
    ],
)
def test_arm_and_shepherd_agree_on_every_retry_note(login: str, body: str, releases: bool) -> None:
    """One truth table: the guard arms exactly when the shepherd would leave the PR queued."""
    fake = _fake(login, body)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert (_shepherd(login, body) == "") is releases
    assert result.armed is releases, result.detail
    assert fake.armed is releases


def test_safe_arm_pr_refuses_up_front_and_names_the_releases(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    fake = _fake(SHARED_BOT, "Authorized retry for this head.")
    monkeypatch.setattr(safe_arm_pr, "_load_guard", lambda: automerge_guard)
    monkeypatch.setattr(automerge_guard, "check_token_identity", lambda **_kwargs: True)
    monkeypatch.setattr(automerge_guard, "_import_arm_cap_module", lambda: None)
    monkeypatch.setattr(automerge_guard, "_default_runner", fake)
    assert safe_arm_pr.main(["o/r", "1", "--arm", "--match-head-commit", HEAD_SHA]) == 1
    assert fake.armed is False
    captured = capsys.readouterr()
    shown = captured.out + captured.err + caplog.text
    assert "manual_dequeue_without_authorization" in shown
    assert "retry authorized" in shown and "openbot-barb" in shown


def test_owner_approval_after_the_removal_keeps_the_arm() -> None:
    """The shepherd honours an owner approval, so the added check must not refuse it."""
    approval = {**_pass_review(OWNER, _ago(1)), "body": "approved"}
    fake = _fake(SHARED_BOT, "Authorized retry for this head.", reviews=[approval])
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail


def test_newer_pass_on_an_attributed_removal_keeps_the_arm() -> None:
    fake = _fake(SHARED_BOT, "Authorized retry for this head.", reason="manual")
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail


def test_shepherd_removal_note_names_the_releases_and_releases_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(automerge_guard, "check_token_identity", lambda **kw: True)
    fake = MergeQueueGh(auto_merge_on=False, in_queue=True)
    automerge_guard.disarm_for_shepherd(
        REPO, PR, detail="manual_dequeue", head_sha=QUEUED_HEAD, revalidate=lambda: True, runner=fake
    )
    note = _dequeue_marks(fake)[0]
    for expected in ("merge shepherd (manual_dequeue)", "retry authorized", OWNER, "openbot-barb"):
        assert expected in note
    assert "@" not in note, "the note must not notify anyone"

    # The guard posts as the shared bot, whose notes the evaluators also read.
    row = {"createdAt": RETRY_AT, "body": note, "author": {"login": SHARED_BOT}}
    assert has_deterministic_failure_or_unauthorized_requeue([], [row], head_sha=HEAD_SHA) == (False, "")
    removal = {"createdAt": REMOVED_AT, "reason": "manual"}
    assert has_deterministic_failure_or_unauthorized_requeue([removal], [row], head_sha=HEAD_SHA)[0] is True
    ejection = {"createdAt": REMOVED_AT, "reason": "failed_checks"}
    assert same_head_ejection_stop([ejection], [row], ejections_cap=1) != ""
    assert _shepherd(SHARED_BOT, note) == "manual_dequeue"
