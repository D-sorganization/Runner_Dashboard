"""TDD tests for #4689: board-secretary chat scope, fleet-watch ordering, and blocked-result
classification that never records a self-reported block as a green run."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from staff.run_token_scopes import extra_run_scopes_for_role
from staff.verification_types import GitHubLookupError, PullRequest


@pytest.mark.unit
def test_board_secretary_has_chat_scope() -> None:
    assert "staff.chat" in extra_run_scopes_for_role("board-secretary")
    assert "staff.chat" not in extra_run_scopes_for_role("maintenance")


@pytest.mark.unit
def test_fleet_watch_prefers_claude() -> None:
    from staff.role_provider_chains import approved_chain_for_role

    assert approved_chain_for_role("fleet-watch")[0] == "claude"


@pytest.mark.unit
def test_blocked_chair_result_is_failed_even_when_cli_exits_zero() -> None:
    from staff.execution_result import classify_execution_result

    result = (
        "STAFF_RESULT: Blocked: prepared local Board packet; 0/4 seats convened "
        "because staff.chat was denied. No consensus or PR."
    )
    status, failure, _, _, _ = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line=result,
        provider="codex",
        transcript_path=None,
        run=SimpleNamespace(role="board-secretary"),
    )
    assert (status, failure) == ("failed", "board_chair_failed")


class _BranchEvidenceProbe:
    """PrProbe stub whose staff-branch answer is fixed per test (#4689)."""

    def __init__(
        self,
        *,
        pr: PullRequest | None = None,
        ahead: int = 0,
        outage: bool = False,
    ) -> None:
        self._pr = pr
        self._ahead = ahead
        self._outage = outage

    def find(self, repo: str, branch: str) -> PullRequest | None:
        if self._outage:
            raise GitHubLookupError("gh unavailable")
        return self._pr

    def get(self, repo: str, number: int) -> PullRequest:
        raise GitHubLookupError("not needed")

    def remote_ahead_by(self, repo: str, branch: str, base: str = "main") -> int:
        return self._ahead


def _remediator_run(role: str = "pr-remediator") -> SimpleNamespace:
    return SimpleNamespace(role=role, repo="D-sorganization/UpstreamDrift", branch=f"staff/{role}-1")


_BLOCKED_RESULT = "STAFF_RESULT: Blocked: reviewed target PR #15143; head unchanged, no commits pushed."


def _classify(
    *,
    role: str = "pr-remediator",
    rc: int = 0,
    result_line: str = _BLOCKED_RESULT,
    probe: object | None = None,
    opens_pr: bool = True,
    provider: str = "codex",
    transcript: str = "",
    tmp_path=None,
    **kwargs: object,
) -> tuple[str, str, bool, str, str]:
    from pathlib import Path

    from staff.execution_result import classify_execution_result

    transcript_path = None
    if transcript:
        assert tmp_path is not None
        transcript_path = Path(tmp_path) / "transcript.log"
        transcript_path.write_text(transcript, encoding="utf-8")
    return classify_execution_result(
        cancelled=False,
        rc=rc,
        result_line=result_line,
        provider=provider,
        transcript_path=transcript_path,
        run=_remediator_run(role),
        opens_pr=opens_pr,
        probe=probe,  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.mark.unit
@pytest.mark.parametrize("role", ["pr-remediator", "issue-remediator"])
def test_blocked_remediator_without_deliverable_is_non_retryable_failure(role: str) -> None:
    status, failure, retryable, remediation, error = _classify(
        role=role,
        probe=_BranchEvidenceProbe(),
    )
    assert (status, failure) == ("failed", "unchanged_head_blocked")
    assert retryable is False
    assert "no commits" in remediation.lower()
    assert error.startswith("Blocked:")


@pytest.mark.unit
def test_blocked_remediator_with_open_pr_is_not_called_unchanged_head() -> None:
    probe = _BranchEvidenceProbe(pr=PullRequest(number=15143, state="open", ci="green"))
    assert _classify(probe=probe)[:3] == ("succeeded", "", False)


@pytest.mark.unit
def test_blocked_remediator_with_pushed_commits_is_not_called_unchanged_head() -> None:
    assert _classify(probe=_BranchEvidenceProbe(ahead=2))[:3] == ("succeeded", "", False)


@pytest.mark.unit
def test_blocked_remediator_probe_outage_never_fabricates_a_failure() -> None:
    assert _classify(probe=_BranchEvidenceProbe(outage=True))[:3] == ("succeeded", "", False)


@pytest.mark.unit
def test_blocked_remediator_without_promised_pr_is_not_judged_on_deliverable() -> None:
    assert _classify(probe=_BranchEvidenceProbe(), opens_pr=False)[:3] == ("succeeded", "", False)


@pytest.mark.unit
def test_blocked_remediator_without_branch_evidence_is_not_judged(tmp_path) -> None:
    probe = _BranchEvidenceProbe()
    from staff.execution_result import classify_execution_result

    status, failure, _, _, _ = classify_execution_result(
        cancelled=False,
        rc=0,
        result_line=_BLOCKED_RESULT,
        provider="codex",
        transcript_path=None,
        run=SimpleNamespace(role="pr-remediator", repo="", branch=""),
        opens_pr=True,
        probe=probe,  # type: ignore[arg-type]
    )
    assert (status, failure) == ("succeeded", "")


@pytest.mark.unit
def test_blocked_remediator_crash_keeps_the_watchdog_diagnosis() -> None:
    status, failure, retryable, _, _ = _classify(
        rc=1,
        probe=_BranchEvidenceProbe(),
        watchdog_failure_class="timeout",
        watchdog_error="run exceeded its wall clock",
    )
    assert (status, failure) == ("failed", "timeout")
    assert retryable is True


@pytest.mark.unit
def test_blocked_remediator_environment_error_wins(tmp_path) -> None:
    status, failure, _, _, _ = _classify(
        probe=_BranchEvidenceProbe(),
        transcript="sandbox mode is enabled but not available on this node\n",
        tmp_path=tmp_path,
    )
    assert (status, failure) == ("failed", "environment_error")


@pytest.mark.unit
def test_green_remediator_result_is_unaffected_by_the_blocked_rule() -> None:
    assert _classify(
        result_line="STAFF_RESULT: Merged PR #15143 after fixing the flaky test.",
        probe=_BranchEvidenceProbe(),
    )[:3] == ("succeeded", "", False)
