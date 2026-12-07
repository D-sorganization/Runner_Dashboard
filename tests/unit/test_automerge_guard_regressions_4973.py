"""RD#4973: automerge-guard replays of the three 2026-12-06 #4954 fixes.

#4960 and #4963 proved the shared module at the parser seam
(``tests/unit/test_verdict_supersession_4954.py``); the guard is the consumer
that actually dequeued and armed real PRs. Every test here replays an incident
through the guard's public seams — :func:`evaluate_hold` and
:func:`arm_auto_merge` — so the *wiring* cannot drift while the parsers stay
green:

- **AD#5990 (shared-App veto retirement):** one fleet App objected, then
  re-approved the same commit. Signal 5 and ``_conflicting_verdict_reasons``
  must clear together — fixing only Signal 5 re-dequeued the PR with the
  conflicting-verdict sentence instead (#4960's stated hazard).
- **GM#6032 (unmarked fleet approval):** a formal ``APPROVED`` review declared
  ``VERDICT: PASS @<sha>`` without the marker heading; the guard must accept it
  as arm evidence instead of citing ``no_independent_verdict_at_head``.
- **AD#5995 (unknown-author provenance):** a modelless collate author; an
  exact-head PASS published by another fleet App login binds, while a hub-relay
  PASS or a payload without ``user.login`` keeps the fail-closed hold.
- **#4920 (event-driven arming):** a ``merge_group`` ejection recorded as a
  deterministic failure on the unchanged head is not lifted by a fresh PASS —
  supersession releases manual dequeues only — while a fix push that moves the
  head returns the PR to the review-then-arm loop.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts import automerge_guard
from shared_scripts.independent_exact_head_review import INDEPENDENT_REVIEW_MARKER
from tests.test_automerge_guard import HEAD_SHA, FakeGh
from tests.unit.test_automerge_guard_queue_hygiene_4784 import _QueueTimelineGh

pytestmark = pytest.mark.unit

CLAUDE_BOT = "d-sorgclaudeagent[bot]"
GEMINI_BOT = "d-sorggeminiagent[bot]"
CODEX_BOT = "d-sorgcodexagent[bot]"
HUB_BOT = "d-sorg-runner-dashboard[bot]"
#: AD#5995's author: a deterministic collate App bot that declares no lane model anywhere.
JULES_BOT = "d-sorg-jules[bot]"

CODEX_AUTHOR_LABEL = "agent-model:gpt-5.2-codex"
CLAUDE_AUTHOR_LABEL = "agent-model:claude-opus-5-5"

#: The AD#5990 reviewer's own model token on both submissions.
VETO_MODEL = "claude-opus-4-5"

STAMP = "%Y-%m-%dT%H:%M:%SZ"
#: AffineDrift#5990's objection and self-approval, verbatim from the timeline.
VETO_AT = "2026-12-06T08:09:58Z"
SELF_PASS_AT = "2026-12-06T08:16:31Z"


def _ago(hours: float) -> str:
    """Live-clock stamp: the re-queue gate's TTL is measured against ``now``."""
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime(STAMP)


def _review(
    state: str,
    body: str,
    login: str,
    at: str,
    *,
    sha: str = HEAD_SHA,
) -> dict[str, Any]:
    """One entry of the REST ``/pulls/{pr}/reviews`` surface."""
    return {
        "state": state,
        "body": body,
        "commit_id": sha,
        "submitted_at": at,
        "html_url": f"https://github.com/o/r/pull/1#pullrequestreview-{at[-6:]}",
        "user": {"login": login},
    }


def _marker_verdict(verdict: str, model: str, sha: str = HEAD_SHA) -> str:
    return f"## {INDEPENDENT_REVIEW_MARKER} (`qwen-desk-3` / `{model}`)\n\nVERDICT: {verdict} @{sha}\n"


def _unmarked(sha: str = HEAD_SHA) -> str:
    """The #6032 receipt shape: a labelled verdict line, no marker heading."""
    return f"VERDICT: PASS @{sha}\nSTAFF_RESULT: PASS\n"


def _veto(login: str = CLAUDE_BOT, at: str = VETO_AT) -> dict[str, Any]:
    return _review("CHANGES_REQUESTED", _marker_verdict("FIX-NEEDED", VETO_MODEL, HEAD_SHA), login, at)


def _pass_review(login: str = CLAUDE_BOT, at: str = SELF_PASS_AT) -> dict[str, Any]:
    return _review("APPROVED", _unmarked(HEAD_SHA), login, at)


def _comment(at: str, body: str, login: str = "some-reviewer") -> dict[str, Any]:
    return {"created_at": at, "body": body, "user": {"login": login}}


# ---------------------------------------------------------------------------
# A. Shared-App veto retirement (AD#5990) through the guard
# ---------------------------------------------------------------------------


def test_self_retired_veto_clears_both_guard_signals_and_arms() -> None:
    """The AD#5990 replay: the objecting App's own later PASS releases the head."""
    fake = FakeGh(labels=[CODEX_AUTHOR_LABEL], reviews=[_veto(), _pass_review()])
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.reasons == (), verdict.reasons
    assert verdict.held is False
    assert verdict.pass_head_sha == HEAD_SHA
    assert verdict.pass_created_at == SELF_PASS_AT
    assert "pullrequestreview" in verdict.approval_link
    result = automerge_guard.arm_auto_merge("o/r", 1, require_pass=True, runner=fake)
    assert result.armed is True, result.detail
    assert fake.armed is True


def test_marker_self_approval_clears_both_guard_signals_too() -> None:
    """Both retirement answers (marker PASS and unmarked PASS) bind through the guard."""
    fake = FakeGh(
        labels=[CODEX_AUTHOR_LABEL],
        reviews=[
            _veto(),
            _review("APPROVED", _marker_verdict("PASS", VETO_MODEL), CLAUDE_BOT, "2026-12-06T09:06:57Z"),
        ],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is False, verdict.reasons
    assert verdict.pass_head_sha == HEAD_SHA


def test_approval_before_the_objection_still_holds_at_the_guard() -> None:
    """Retirement is chronological (#4782): approve first, object later, the veto stands."""
    fake = FakeGh(
        labels=[CODEX_AUTHOR_LABEL],
        reviews=[_pass_review(at="2026-12-06T08:00:00Z"), _veto()],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is True
    assert "FIX-NEEDED" in verdict.describe()
    assert "conflicting" in verdict.describe()
    assert verdict.pass_head_sha == ""
    result = automerge_guard.arm_auto_merge("o/r", 1, require_pass=True, runner=fake)
    assert result.armed is False
    assert result.detail == "held"
    assert fake.armed is False


def test_a_second_reviewer_cannot_retire_the_veto_at_the_guard() -> None:
    """The #4778 rail end to end: another reviewer's PASS keeps both sentences live."""
    fake = FakeGh(labels=[CODEX_AUTHOR_LABEL], reviews=[_veto(), _pass_review(login=GEMINI_BOT)])
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is True
    assert "FIX-NEEDED" in verdict.describe()
    assert "conflicting independent exact-head verdicts" in verdict.describe()
    assert verdict.pass_head_sha == ""


# ---------------------------------------------------------------------------
# B. Unmarked fleet approval as arm evidence (GM#6032) through the guard
# ---------------------------------------------------------------------------


def test_unmarked_fleet_approval_becomes_the_arm_evidence() -> None:
    """The GM#6032 replay: the guard must arm, not cite no_independent_verdict_at_head."""
    fake = FakeGh(
        labels=[CLAUDE_AUTHOR_LABEL],
        reviews=[_review("APPROVED", _unmarked(HEAD_SHA), GEMINI_BOT, "2026-12-06T10:04:18Z")],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is False, verdict.reasons
    assert verdict.pass_head_sha == HEAD_SHA
    result = automerge_guard.arm_auto_merge("o/r", 1, require_pass=True, runner=fake)
    assert result.armed is True, result.detail


def test_bare_approved_click_still_holds_no_independent_verdict() -> None:
    """#4885 through the guard: the approval state alone is still not evidence."""
    fake = FakeGh(
        labels=[CLAUDE_AUTHOR_LABEL],
        reviews=[_review("APPROVED", "Looks good to me", GEMINI_BOT, "2026-12-06T10:04:18Z")],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is True
    assert "no_independent_verdict_at_head" in verdict.describe()
    assert verdict.pass_head_sha == ""


# ---------------------------------------------------------------------------
# C. Unknown-author provenance (AD#5995) through the guard
# ---------------------------------------------------------------------------


def test_guard_clears_modelless_author_with_marker_pass_from_other_fleet_app() -> None:
    """A collate head with no model anywhere arms on another fleet App's marker PASS."""
    fake = FakeGh(
        author_login=JULES_BOT,
        reviews=[_review("APPROVED", _marker_verdict("PASS", "gpt-5.2"), GEMINI_BOT, "2026-12-06T14:04:23Z")],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is False, verdict.reasons
    assert verdict.pass_head_sha == HEAD_SHA
    result = automerge_guard.arm_auto_merge("o/r", 1, require_pass=True, runner=fake)
    assert result.armed is True, result.detail


def test_guard_holds_relayed_pass_for_modelless_author() -> None:
    """The hub relay republishes other reviewers, so it authenticates no independence (#4746)."""
    fake = FakeGh(
        author_login=JULES_BOT,
        issue_comments=[_comment("2026-12-06T14:04:23Z", _marker_verdict("PASS", "claude-4.6"), HUB_BOT)],
    )
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is True
    assert "author model unknown" in verdict.describe()
    assert verdict.pass_head_sha == ""


def test_guard_fails_closed_without_an_author_login() -> None:
    """Nothing is provably non-author against an empty login: the hold stands (#4963)."""
    fake = FakeGh(reviews=[_pass_review(login=CODEX_BOT, at="2026-12-06T14:04:23Z")])
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is True
    assert "author model unknown" in verdict.describe()


# ---------------------------------------------------------------------------
# D. Event-driven arming (#4920): the re-queue gate on merge_group ejections
# ---------------------------------------------------------------------------


def _ejected_gh(*, head_date: str | None = None) -> _QueueTimelineGh:
    """A merge-queue PR evicted by ``failed_checks`` with the responder's audit note."""
    return _QueueTimelineGh(
        labels=[CODEX_AUTHOR_LABEL],
        queue_events=[(_ago(2), "removed_from_merge_queue", "failed_checks")],
        issue_comments=[_comment(_ago(2), f"deterministic failure on head {HEAD_SHA} in merge_group")],
        reviews=[_review("APPROVED", _marker_verdict("PASS", "claude-sonnet-4-6"), CLAUDE_BOT, _ago(1))],
        head_date=head_date if head_date is not None else _ago(150),
    )


def test_merge_group_ejection_holds_the_unchanged_head_past_a_fresh_pass() -> None:
    """A PASS lifts a manual dequeue (#4831) but never a deterministic queue failure."""
    fake = _ejected_gh()
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is False, verdict.reasons
    assert verdict.pass_head_sha == HEAD_SHA, "the review evidence is live; the gate is the re-queue, not Signal 5"
    result = automerge_guard.arm_auto_merge("o/r", 1, require_pass=True, runner=fake)
    assert result.armed is False
    assert "re-queue suppressed" in result.detail
    assert "deterministic_failure_unchanged_head" in result.detail
    assert fake.armed is False


def test_fix_push_back_to_review_lands_the_arm() -> None:
    """The #4920 loop closes only on a new head: fix push, fresh review, arm proceeds."""
    fake = _ejected_gh(head_date=_ago(1))
    result = automerge_guard.arm_auto_merge("o/r", 1, require_pass=True, runner=fake)
    assert result.armed is True, result.detail
    assert "re-queue suppressed" not in result.detail
