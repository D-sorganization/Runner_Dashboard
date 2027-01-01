"""RD #4251 slice: the arming entrypoints refuse an approval that predates the head.

Wires :mod:`shared_scripts.approval_head_freshness` through the guard's public arm seam
(:func:`automerge_guard.arm_auto_merge`) and through ``scripts/safe_arm_pr.py --arm``, the
command the event-driven auto-arm worker actually runs. Fixtures replay the UpstreamDrift
#16967 shape: an ``APPROVED`` review GitHub reports as bound to the current head, filed
before that commit existed, whose reviewed commit carries a different tree.

Hermetic: :class:`FakeGh` replays every ``gh`` route, so nothing reaches GitHub.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from tests.test_automerge_guard import HEAD_SHA, FakeGh, _completed, automerge_guard
from tests.unit.test_automerge_guard_admission_veto_4972 import CLAUDE_BOT, _pass_review
from tests.unit.test_safe_arm_pr_4919 import REPO, safe_arm_pr

pytestmark = pytest.mark.unit

AUTHOR_LABEL = "agent-model:codex-desk-001"
REVIEWED_SHA = "b" * 40
REVIEWED_TREE = "c" * 40
HEAD_TREE = "d" * 40
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _ago(hours: float) -> str:
    """A UTC stamp ``hours`` before now, so no freshness rule sees a stale record."""
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime(STAMP)


REVIEWED_AT = _ago(8)
HEAD_AT = _ago(6)
#: Filed between the reviewed commit and the head: it cannot have seen the head.
PRE_HEAD_AT = _ago(7)
POST_HEAD_AT = _ago(2)


def _row(sha: str, at: str, tree: str, parents: tuple[str, ...] = ()) -> dict[str, object]:
    return {
        "sha": sha,
        "author": {"login": "d-sorgcodexagent[bot]"},
        "commit": {
            "committer": {"date": at},
            "tree": {"sha": tree},
            "message": "feat: slice\n\nAgent-Id: codex",
        },
        "parents": [{"sha": parent} for parent in parents],
    }


class _HistoryGh(FakeGh):
    """``FakeGh`` that also answers ``/pulls/{pr}/commits`` with real git objects."""

    def __init__(self, *, commit_rows: list[dict[str, object]], **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.commit_rows = commit_rows

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        joined = " ".join(cmd)
        if "/pulls/" in joined and "/commits" in joined:
            self.calls.append(list(cmd))
            return _completed(json.dumps(self.commit_rows))
        return super().__call__(cmd)


def _fake(*, approved_at: str, head_tree: str = HEAD_TREE, history: bool = True) -> FakeGh:
    """A PR whose only approval predates the current head unless ``approved_at`` says otherwise."""
    rows = [_row(REVIEWED_SHA, REVIEWED_AT, REVIEWED_TREE), _row(HEAD_SHA, HEAD_AT, head_tree, (REVIEWED_SHA,))]
    return _HistoryGh(
        commit_rows=rows if history else [],
        labels=[AUTHOR_LABEL],
        reviews=[_pass_review(CLAUDE_BOT, approved_at)],
        head_date=HEAD_AT,
    )


def test_the_entrypoint_guards_through_the_same_guard() -> None:
    """The gate must sit in the module ``safe_arm_pr`` arms with, not beside it."""
    assert callable(getattr(safe_arm_pr._load_guard(), "_pre_head_approval_refusal", None))


# ---------------------------------------------------------------------------
# (a) an approval filed before the head commit is refused at the arm seam
# ---------------------------------------------------------------------------


def test_arm_refuses_an_approval_that_predates_a_content_changing_head() -> None:
    fake = _fake(approved_at=PRE_HEAD_AT)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "REFUSED pre_head_approval:" in result.detail
    assert PRE_HEAD_AT in result.detail and HEAD_AT in result.detail
    assert fake.armed is False, "a pre-head approval must never reach `gh pr merge --auto`"


def test_entrypoint_refuses_and_reports_the_reason_code(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``safe_arm_pr --arm`` is what the auto-arm worker runs; the code must reach its stdout."""
    fake = _fake(approved_at=PRE_HEAD_AT)
    monkeypatch.setattr(safe_arm_pr, "_load_guard", lambda: automerge_guard)
    monkeypatch.setattr(automerge_guard, "_default_runner", fake)
    monkeypatch.setattr(automerge_guard, "check_token_identity", lambda **_kwargs: True)
    monkeypatch.setattr(automerge_guard, "_import_arm_cap_module", lambda: None)

    code = safe_arm_pr.main([REPO, "1", "--arm", "--match-head-commit", HEAD_SHA, "--event-id", "evt-4251"])

    assert code == 1
    assert "REFUSED pre_head_approval:" in capsys.readouterr().out
    assert fake.armed is False


# ---------------------------------------------------------------------------
# (b) the two allowances, each separated from (a) by exactly one variable
# ---------------------------------------------------------------------------


def test_arm_refuses_pre_head_approval_even_when_the_tree_matches() -> None:
    """Same stamps as the refusal above; only the head's tree differs. The PASS
    declares the head itself, not a verified ancestor, so tree identity alone
    cannot clear a pre-head approval at the arm seam (Barb matrix (d))."""
    fake = _fake(approved_at=PRE_HEAD_AT, head_tree=REVIEWED_TREE)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "REFUSED pre_head_approval:" in result.detail
    assert fake.armed is False


def test_arm_allows_when_the_approval_postdates_the_head() -> None:
    """Same trees as the refusal above; only the approval's stamp differs."""
    fake = _fake(approved_at=POST_HEAD_AT)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail
    assert fake.armed is True


# ---------------------------------------------------------------------------
# (a) fail closed: unreadable history or stamp refuses (Barb matrix (a))
# ---------------------------------------------------------------------------


def test_arm_refuses_when_the_history_rows_carry_no_git_facts() -> None:
    """An empty/unreadable commit history must refuse, never silently allow."""
    fake = _fake(approved_at=PRE_HEAD_AT, history=False)
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    # Empty history now fails closed at the contributor read (#5337) before the
    # pre-head gate; either refusal surface is fail-closed, never an arm.
    surface = result.detail + " " + " ".join(result.verdict.reasons)
    assert "REFUSED pre_head_approval:" in surface or "unreadable" in surface
    assert fake.armed is False


def test_pre_head_refusal_when_the_pass_stamp_is_missing() -> None:
    verdict = automerge_guard.HoldVerdict(held=False, head_sha=HEAD_SHA, pass_head_sha=HEAD_SHA, pass_created_at="")
    reason = automerge_guard._pre_head_approval_refusal("o/r", 1, verdict, _fake(approved_at=PRE_HEAD_AT))
    assert reason.startswith("REFUSED pre_head_approval:")


def test_pre_head_refusal_when_the_history_read_fails() -> None:
    class _BoomGh(_HistoryGh):
        def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
            joined = " ".join(cmd)
            if "/pulls/" in joined and "/commits" in joined:
                raise RuntimeError("commits boom")
            return super().__call__(cmd)

    verdict = automerge_guard.HoldVerdict(
        held=False, head_sha=HEAD_SHA, pass_head_sha=HEAD_SHA, pass_created_at=PRE_HEAD_AT
    )
    fake = _BoomGh(commit_rows=[], labels=[AUTHOR_LABEL], reviews=[_pass_review(CLAUDE_BOT, PRE_HEAD_AT)])
    reason = automerge_guard._pre_head_approval_refusal("o/r", 1, verdict, fake)
    assert reason.startswith("REFUSED pre_head_approval:")


def test_guard_reads_the_commit_history_the_rule_needs() -> None:
    """Prove the rule is reachable on the arm path rather than dead code."""
    fake = _fake(approved_at=PRE_HEAD_AT)
    automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    history_calls = [call for call in fake.calls if "/pulls/" in " ".join(call) and "/commits" in " ".join(call)]
    assert history_calls, "the gate never read the PR commit history"
