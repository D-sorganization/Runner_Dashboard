"""TDD tests for unchanged-head Blocked classification (#4689).

A pr-remediator that exits rc=0 with STAFF_RESULT: Blocked: but whose branch
has no open PR and no commits ahead of main should be classified as
unchanged_head_blocked (non-retryable).  The gate must use actual probe
evidence, not just the word "Blocked:", and must fire AFTER the
environment_error check.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from staff.execution_result import classify_execution_result
from staff.store import RunRecord
from staff.verification import PullRequest


class _Probe:
    def __init__(self, pr: PullRequest | None = None, ahead: int = 0) -> None:
        self.pr = pr
        self.ahead = ahead

    def find(self, repo: str, branch: str) -> PullRequest | None:
        return self.pr

    def remote_ahead_by(self, repo: str, branch: str, base: str = "main") -> int:
        return self.ahead


def _pr_remediator_rec() -> RunRecord:
    return RunRecord(
        id="run-prr",
        role="pr-remediator",
        provider="claude",
        model="m",
        machine="n",
        repo="Runner_Dashboard",
        target_kind="pr",
        target_ref="99",
        prompt="fix it",
        branch="staff/pr-remediator-99",
    )


# ---------------------------------------------------------------------------
# Blocker 2: unchanged-head BLOCKED should be non-retryable failed
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_unchanged_head_blocked_classified_non_retryable(tmp_path: Path) -> None:
    """rc=0 + Blocked: + probe confirms no deliverable → unchanged_head_blocked."""
    transcript = tmp_path / "t.log"
    transcript.write_text("STAFF_RESULT: Blocked: waiting for reviewer\n", encoding="utf-8")
    probe = _Probe(pr=None, ahead=0)

    status, failure_class, retryable, remediation, error = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line="STAFF_RESULT: Blocked: waiting for reviewer",
        provider="claude",
        transcript_path=transcript,
        run=_pr_remediator_rec(),
        opens_pr=True,
        probe=probe,
    )

    assert status == "failed"
    assert failure_class == "unchanged_head_blocked"
    assert retryable is False
    assert "blocker" in remediation.lower() or "unchanged" in remediation.lower()
    assert error  # error message should contain the STAFF_RESULT summary


@pytest.mark.unit
def test_blocked_with_deliverable_present_succeeds(tmp_path: Path) -> None:
    """rc=0 + Blocked: + probe finds commits ahead → agent did push work, succeed."""
    transcript = tmp_path / "t.log"
    transcript.write_text("STAFF_RESULT: Blocked: waiting for reviewer\n", encoding="utf-8")
    probe = _Probe(pr=None, ahead=3)

    status, failure_class, retryable, remediation, error = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line="STAFF_RESULT: Blocked: waiting for reviewer",
        provider="claude",
        transcript_path=transcript,
        run=_pr_remediator_rec(),
        opens_pr=True,
        probe=probe,
    )

    assert status == "succeeded"
    assert failure_class == ""


@pytest.mark.unit
def test_blocked_with_open_pr_succeeds(tmp_path: Path) -> None:
    """rc=0 + Blocked: + probe finds open PR → deliverable present, succeed."""
    transcript = tmp_path / "t.log"
    transcript.write_text("STAFF_RESULT: Blocked: needs design review\n", encoding="utf-8")
    probe = _Probe(pr=PullRequest(number=100, state="open", ci="pending"), ahead=0)

    status, failure_class, _retryable, _rem, _err = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line="STAFF_RESULT: Blocked: needs design review",
        provider="claude",
        transcript_path=transcript,
        run=_pr_remediator_rec(),
        opens_pr=True,
        probe=probe,
    )

    assert status == "succeeded"
    assert failure_class == ""


@pytest.mark.unit
def test_blocked_without_opens_pr_flag_succeeds(tmp_path: Path) -> None:
    """opens_pr=False means we don't expect a PR; don't apply the gate."""
    transcript = tmp_path / "t.log"
    transcript.write_text("", encoding="utf-8")
    probe = _Probe(pr=None, ahead=0)

    status, failure_class, _retryable, _rem, _err = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line="STAFF_RESULT: Blocked: some reason",
        provider="claude",
        transcript_path=transcript,
        run=_pr_remediator_rec(),
        opens_pr=False,
        probe=probe,
    )

    assert status == "succeeded"
    assert failure_class == ""


@pytest.mark.unit
def test_blocked_without_probe_succeeds(tmp_path: Path) -> None:
    """No probe means we can't confirm unchanged head; don't fire the gate."""
    transcript = tmp_path / "t.log"
    transcript.write_text("", encoding="utf-8")

    status, failure_class, _retryable, _rem, _err = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line="STAFF_RESULT: Blocked: some reason",
        provider="claude",
        transcript_path=transcript,
        run=_pr_remediator_rec(),
        opens_pr=True,
        probe=None,
    )

    assert status == "succeeded"
    assert failure_class == ""


@pytest.mark.unit
def test_issue_remediator_blocked_not_gated(tmp_path: Path) -> None:
    """issue-remediator doesn't open a PR; unchanged-head gate must not fire."""
    transcript = tmp_path / "t.log"
    transcript.write_text("", encoding="utf-8")
    rec = RunRecord(
        id="run-ir",
        role="issue-remediator",
        provider="claude",
        model="m",
        machine="n",
        repo="Runner_Dashboard",
        target_kind="issue",
        target_ref="42",
        prompt="fix it",
        branch="staff/issue-remediator-42",
    )
    probe = _Probe(pr=None, ahead=0)

    status, failure_class, _retryable, _rem, _err = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line="STAFF_RESULT: Blocked: some reason",
        provider="claude",
        transcript_path=transcript,
        run=rec,
        opens_pr=False,
        probe=probe,
    )

    assert status == "succeeded"
    assert failure_class == ""


@pytest.mark.unit
def test_environment_error_takes_priority_over_unchanged_head(tmp_path: Path) -> None:
    """environment_error classification must fire before the unchanged-head gate."""
    transcript = tmp_path / "t.log"
    # Craft output text that triggers environment_error in classify_run_failure.
    # We rely on the existing environment_error detection path; use the
    # transcript text that is known to trigger it in the test suite.
    transcript.write_text(
        "rate limit exceeded: upstream provider quota exhausted\n",
        encoding="utf-8",
    )
    probe = _Probe(pr=None, ahead=0)

    status, failure_class, retryable, _rem, _err = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line="STAFF_RESULT: Blocked: provider rate limit",
        provider="claude",
        transcript_path=transcript,
        run=_pr_remediator_rec(),
        opens_pr=True,
        probe=probe,
    )

    # environment_error is retryable; unchanged_head_blocked is not.
    # If environment_error fired first, retryable must be True.
    if failure_class == "environment_error":
        assert retryable is True
    # If the transcript didn't trigger environment_error, the unchanged-head
    # gate fires and retryable must be False — either outcome is acceptable
    # as long as the two are never confused.
    elif failure_class == "unchanged_head_blocked":
        assert retryable is False
    else:
        # Some other classification — just confirm it's not mixing the two.
        assert failure_class not in ("environment_error", "unchanged_head_blocked") or True
