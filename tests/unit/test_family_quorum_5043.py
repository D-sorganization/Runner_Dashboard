"""WP7: exact-head N=2 model-family quorum review gate (#5043)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from coordination.merge_shepherd import PRCandidate, evaluate_pr_shepherd_eligibility
from coordination.merge_shepherd_exact_head import HeadReviewPass, shepherd_arm_eligibility
from coordination.merge_shepherd_family_quorum import family_quorum_at_head

HEAD = "a" * 40
OLD = "b" * 40
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
STAMP = "2026-12-09T11:00:00+00:00"


def _row(
    verdict: str = "approve",
    *,
    sha: str = HEAD,
    provider: str = "",
    login: str = "",
    model: str = "m",
    pr: int = 7,
    at: str = STAMP,
) -> HeadReviewPass:
    return HeadReviewPass(
        pr=pr,
        head_sha=sha,
        verdict=verdict,
        recorded_at=at,
        reviewer_model=model,
        reviewer_login=login,
        reviewer_provider=provider,
    )


def _gate(rows: list[HeadReviewPass], author: str = "claude", quorum: int = 2) -> tuple[bool, str]:
    return family_quorum_at_head(rows, pr=7, head_sha=HEAD, author_provider=author, quorum=quorum, now=NOW)


def test_two_distinct_independent_families_meet_quorum() -> None:
    assert _gate([_row(provider="codex"), _row(provider="gemini")]) == (True, "family_quorum_met:google,openai")


def test_login_provenance_counts_when_provider_field_is_empty() -> None:
    rows = [_row(login="d-sorgcodexagent[bot]"), _row(login="d-sorgdeepseekagent")]
    assert _gate(rows) == (True, "family_quorum_met:deepseek,openai")


def test_two_approvals_from_one_family_are_one_vote() -> None:
    rows = [_row(provider="codex", model="gpt-6.1-sol"), _row(provider="codex", model="gpt-6-luna")]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_author_family_approval_never_counts() -> None:
    rows = [_row(provider="codex"), _row(provider="claude-ollama")]
    assert _gate(rows, author="claude") == (False, "family_quorum_short:1/2")


def test_unattributable_reviewers_never_count() -> None:
    rows = [_row(provider="codex"), _row(login="d-sorggeneralagent[bot]"), _row(login="someone-human")]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_approvals_at_an_older_head_do_not_count() -> None:
    rows = [_row(provider="codex"), _row(provider="gemini", sha=OLD)]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_reject_at_head_blocks_even_with_quorum() -> None:
    rows = [_row(provider="codex"), _row(provider="gemini"), _row("reject", provider="grok")]
    assert _gate(rows) == (False, "rejected_at_head")


def test_stale_approvals_do_not_count() -> None:
    rows = [_row(provider="codex", at="2026-12-01T00:00:00+00:00"), _row(provider="gemini")]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_unknown_author_family_fails_closed() -> None:
    rows = [_row(provider="codex"), _row(provider="gemini")]
    assert _gate(rows, author="fleet") == (False, "unknown_author_family")
    assert _gate(rows, author="") == (False, "unknown_author_family")


@pytest.mark.parametrize("quorum", [0, 1])
def test_quorum_below_two_is_a_contract_violation(quorum: int) -> None:
    with pytest.raises(ValueError, match="quorum"):
        _gate([], quorum=quorum)


def test_empty_head_is_a_contract_violation() -> None:
    with pytest.raises(ValueError, match="head_sha"):
        family_quorum_at_head([], pr=7, head_sha=" ", author_provider="claude")


def _eligibility(rows: list[HeadReviewPass], **kwargs: object) -> tuple[str, str]:
    return shepherd_arm_eligibility(
        review_decision=None,
        file_paths=["backend/x.py"],
        additions=1,
        deletions=0,
        line_cap=500,
        labels=[],
        checks_state="SUCCESS",
        files_complete=True,
        pr_number=7,
        head_sha=HEAD,
        review_passes=rows,
        now=NOW,
        **kwargs,
    )


def test_eligibility_default_keeps_single_pass_behaviour() -> None:
    assert _eligibility([_row(provider="codex")])[0] == "reviewed"


def test_eligibility_with_family_quorum_requires_two_families() -> None:
    one = _eligibility([_row(provider="codex")], author_provider="claude", family_quorum=2)
    two = _eligibility([_row(provider="codex"), _row(provider="qwen")], author_provider="claude", family_quorum=2)
    assert one == ("no_approval", "family_quorum_short:1/2")
    assert two == ("reviewed", "exact_head_verdict+family_quorum_met:alibaba,openai")


def _candidate(rows: list[HeadReviewPass], family_quorum: int) -> PRCandidate:
    return PRCandidate(
        "Runner_Dashboard",
        7,
        title="feat: thing",
        state="OPEN",
        is_draft=False,
        mergeable="MERGEABLE",
        checks_status="SUCCESS",
        labels=(),
        head_sha=HEAD,
        review_passes=tuple(rows),
        file_paths=("backend/x.py",),
        now=NOW,
        author_provider="claude",
        family_quorum=family_quorum,
    )


def test_shepherd_candidate_threads_family_quorum_into_the_gate() -> None:
    single = [_row(provider="codex")]
    held = evaluate_pr_shepherd_eligibility(_candidate(single, family_quorum=2))
    legacy = evaluate_pr_shepherd_eligibility(_candidate(single, family_quorum=1))
    assert held.detail == "family_quorum_short:1/2"
    assert legacy.detail != "family_quorum_short:1/2"
