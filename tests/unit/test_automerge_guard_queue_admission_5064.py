"""RD #5064: pre-approval queue admission obeys the #4976 exact-head PASS gate.

Observed 2026-12-09 during the Bob Run 80 audit (issue body). #4976 blocked
arming a fleet ``main`` without an independent exact-head PASS, but only on
``arm_auto_merge``. ``enqueue_stalled_pr`` is the ``enqueuePullRequest`` seam
used by the shepherd and by author agents (``requeue_stalled_merges``): it
reached the merge queue with no PASS at all, so pre-approval admission was a
live bypass of the same rule.

These replays fail first. They pin:

1. A fleet main refuses queue admission without an exact-head PASS.
2. A certified independent PASS at the live head still admits the PR.
3. A PASS at another head admits nothing — the pin is on the evaluated head.
4. Non-fleet repos and non-``main`` bases keep the pre-#4976 semantics.
5. The #4994 ejection ledger is recorded before the PASS refusal, so the
   suppression evidence survives the new gate.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts import automerge_guard
from tests.test_automerge_guard import HEAD_SHA, CleanGh, _completed
from tests.unit.test_automerge_guard_queue_ejection_4994 import (
    BOT,
    EJECTED_AT,
    HEAD_1,
    STOP,
    FakeQueueGh,
    _row,
)

pytestmark = pytest.mark.unit

RD = "D-sorganization/Runner_Dashboard"
UD = "D-sorganization/UpstreamDrift"
RM = "D-sorganization/Repository_Management"
AUTHOR_BOT = "d-sorgclaudeagent[bot]"
OTHER_HEAD = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def _pass_comment(sha: str = HEAD_SHA) -> dict[str, Any]:
    """The certified shape the independent-review parser accepts (#4249)."""
    return {
        "body": (
            f"### Independent Exact-Head Acceptance Review (`seat` / `antigravity-Brick`) — Verdict: `PASS @{sha}`"
        ),
        "created_at": "2026-11-10T08:00:00Z",
        "user": {"login": "d-sorg-runner-dashboard[bot]"},
    }


AUTHOR_LABEL = "agent-model:gpt-5-codex"


def _queue_gh(*, reviews: Sequence[dict[str, Any]] = ()) -> CleanGh:
    """A clean, armed PR on a queue base that ``evaluate_hold`` does *not* hold.

    Without a verdict comment the only silent state is an unlabelled PR whose
    author model is unknown — the exact shape the audit saw admitted. A
    certified PASS needs the author-model label to be accepted, so the label is
    added only when one is supplied; any refusal here can then come only from
    the #4976 admission gate.
    """
    labels = [AUTHOR_LABEL] if reviews else []
    return CleanGh(queue=True, labels=labels, issue_comments=list(reviews))


def _enqueue_calls(fake: CleanGh) -> list[list[str]]:
    return [c for c in fake.calls if "enqueuePullRequest" in " ".join(c)]


class _BaseGh(CleanGh):
    """CleanGh targeting a non-``main`` base (``pass_gate_required`` reads the base)."""

    def __init__(self, base_ref: str, **kw: Any) -> None:
        super().__init__(**kw)
        base = self.pull["base"]
        assert isinstance(base, dict)
        base["ref"] = base_ref

    def __call__(self, cmd: Sequence[str]) -> Any:
        argv = list(cmd)
        if any("/rules/branches/" in part for part in argv):
            self.calls.append(argv)
            return _completed("merge_queue\n")
        return super().__call__(cmd)


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "arm-refusals.json"
    monkeypatch.setenv("AUTO_ARM_REFUSALS_PATH", str(path))
    return path


# ---------------------------------------------------------------------------
# A. The defect: a fleet main is admitted with no PASS
# ---------------------------------------------------------------------------


def test_fleet_main_stalled_pr_without_a_pass_is_never_enqueued() -> None:
    """The audited hole: an author agent could put an unreviewed head on the queue."""
    fake = _queue_gh()
    result = automerge_guard.enqueue_stalled_pr(RD, 7, runner=fake)
    assert result.armed is False, result.detail
    assert "no independent PASS recorded at head" in result.detail
    assert _enqueue_calls(fake) == []


@pytest.mark.parametrize("repo", [RD, UD, RM])
def test_every_protected_fleet_main_shares_the_admission_gate(repo: str) -> None:
    fake = _queue_gh()
    result = automerge_guard.enqueue_stalled_pr(repo, 7, runner=fake)
    assert result.armed is False, result.detail
    assert _enqueue_calls(fake) == []


# ---------------------------------------------------------------------------
# B. The gate admits exactly what #4976 admits
# ---------------------------------------------------------------------------


def test_fleet_main_with_an_exact_head_pass_is_enqueued_once() -> None:
    fake = _queue_gh(reviews=[_pass_comment(HEAD_SHA)])
    result = automerge_guard.enqueue_stalled_pr(RD, 7, runner=fake)
    assert result.armed is True, result.detail
    calls = _enqueue_calls(fake)
    assert len(calls) == 1
    assert f"oid={HEAD_SHA}" in calls[0]


def test_a_pass_at_another_head_does_not_admit_the_evaluated_head() -> None:
    """Signal 5 refuses a head with only an off-head verdict; the gate agrees.

    The refusal is layered (``evaluate_hold`` names the missing verdict first), so
    this replay pins the admission outcome — refused, nothing enqueued — not the
    wording of whichever layer refused.
    """
    fake = _queue_gh(reviews=[_pass_comment(OTHER_HEAD)])
    result = automerge_guard.enqueue_stalled_pr(RD, 7, runner=fake)
    assert result.armed is False, result.detail
    assert _enqueue_calls(fake) == []


# ---------------------------------------------------------------------------
# C. The pre-#4976 contract is unchanged outside the gate
# ---------------------------------------------------------------------------


def test_non_fleet_repo_keeps_the_pre_4976_opt_in_semantics() -> None:
    fake = CleanGh(queue=True)
    result = automerge_guard.enqueue_stalled_pr("o/r", 7, runner=fake)
    assert result.armed is True, result.detail


def test_fleet_repo_targeting_a_non_main_base_is_not_gated() -> None:
    fake = _BaseGh("release/1.0", queue=True)
    result = automerge_guard.enqueue_stalled_pr(RD, 7, runner=fake)
    assert result.armed is True, result.detail


# ---------------------------------------------------------------------------
# D. Suppression still runs, and records, before the PASS refusal
# ---------------------------------------------------------------------------


def test_bot_ejection_is_recorded_before_the_pass_gate_refuses(ledger: Path) -> None:
    """Precedence (#4784/#4994): the ledger keeps its evidence even with no PASS."""
    fake = FakeQueueGh(queue_rows=[_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", BOT)])
    result = automerge_guard.enqueue_stalled_pr(RD, 7, runner=fake)
    assert result.armed is False
    assert STOP in result.detail
    assert fake.enqueues == []
    assert ledger.exists(), "the ejection must be persisted before any PASS refusal"
    assert f"{RD}#7@{HEAD_1[:12]}" in ledger.read_text(encoding="utf-8")
