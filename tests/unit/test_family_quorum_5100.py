"""WP7 hardening: family-quorum veto persistence and model-family attribution (#5100).

Regression fixtures for the #5095 review: per-partition latest-verdict reduction,
fail-closed vetoes, model-aware attribution for multi-vendor routers, canonical
freshness/clock-skew handling and strict argument validation.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from coordination.merge_shepherd import IneligibleReason, PRCandidate, evaluate_pr_shepherd_eligibility
from coordination.merge_shepherd_exact_head import HeadReviewPass, shepherd_arm_eligibility
from coordination.merge_shepherd_family_quorum import family_quorum_at_head

HEAD = "a" * 40
OLD = "b" * 40
OTHER_HEAD = "c" * 40
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
T0 = "2026-12-09T11:00:00+00:00"
T1 = "2026-12-09T11:05:00+00:00"
T2 = "2026-12-09T11:10:00+00:00"
T3 = "2026-12-09T11:15:00+00:00"


def _row(
    verdict: str = "approve",
    *,
    sha: str = HEAD,
    provider: str = "",
    login: str = "",
    model: str = "m",
    pr: int = 7,
    at: str = T0,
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


def _gate(
    rows: list[HeadReviewPass],
    *,
    author: str = "claude",
    author_model: str = "",
    author_login: str = "",
    quorum: int = 2,
    ttl_hours: int = 72,
    now: datetime = NOW,
) -> tuple[bool, str]:
    return family_quorum_at_head(
        rows,
        pr=7,
        head_sha=HEAD,
        author_provider=author,
        author_model=author_model,
        author_login=author_login,
        quorum=quorum,
        now=now,
        ttl_hours=ttl_hours,
    )


def _eligibility(
    rows: list[HeadReviewPass],
    *,
    review_decision: str | None = None,
    **kwargs: object,
) -> tuple[str, str]:
    return shepherd_arm_eligibility(
        review_decision=review_decision,
        file_paths=["backend/x.py"],
        additions=1,
        deletions=0,
        line_cap=500,
        labels=(),
        checks_state="SUCCESS",
        files_complete=True,
        pr_number=7,
        head_sha=HEAD,
        review_passes=rows,
        now=NOW,
        **kwargs,
    )


def _candidate(rows: tuple[HeadReviewPass, ...], **kwargs: object) -> PRCandidate:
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
        review_passes=rows,
        file_paths=("backend/x.py",),
        now=NOW,
        **kwargs,
    )


# --- P1-1: per-partition latest verdict, persistent reject veto -----------------


def test_fq_p1_01_cross_family_veto_survives_later_foreign_approvals() -> None:
    rows = [
        _row("reject", provider="grok", at=T0),
        _row("approve", provider="codex", at=T1),
        _row("approve", provider="gemini", at=T2),
    ]
    assert _gate(rows) == (False, "rejected_at_head")


def test_fq_p1_02_author_family_approve_does_not_clear_independent_reject() -> None:
    rows = [
        _row("approve", provider="codex", at=T0),
        _row("approve", provider="gemini", at=T0),
        _row("reject", provider="grok", at=T1),
        _row("approve", provider="claude", at=T2),
    ]
    assert _gate(rows) == (False, "rejected_at_head")


def test_fq_p1_03_same_family_clears_its_own_prior_reject() -> None:
    rows = [
        _row("reject", provider="grok", at=T0),
        _row("approve", provider="grok", at=T1),
        _row("approve", provider="codex", at=T2),
    ]
    assert _gate(rows) == (True, "family_quorum_met:openai,xai")


def test_fq_p1_04_intra_family_approve_then_reject_vetoes() -> None:
    rows = [
        _row("approve", provider="codex", at=T0),
        _row("reject", provider="codex", at=T1),
        _row("approve", provider="gemini", at=T2),
    ]
    assert _gate(rows) == (False, "rejected_at_head")


def test_fq_p1_05_intra_family_approve_then_comment_retires_approval() -> None:
    rows = [
        _row("approve", provider="codex", at=T0),
        _row("comment", provider="codex", at=T1),
        _row("approve", provider="gemini", at=T2),
    ]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_fq_p1_06_intra_family_approve_then_withdraw_retires_approval() -> None:
    rows = [
        _row("approve", provider="codex", at=T0),
        _row("withdraw", provider="codex", at=T1),
        _row("approve", provider="gemini", at=T2),
    ]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_fq_p1_07_withdraw_clears_only_its_own_partition_reject() -> None:
    rows = [
        _row("reject", provider="grok", at=T0),
        _row("reject", provider="qwen", at=T0),
        _row("withdraw", provider="grok", at=T1),
        _row("approve", provider="codex", at=T2),
        _row("approve", provider="gemini", at=T2),
    ]
    assert _gate(rows) == (False, "rejected_at_head")


def test_fq_p1_08_same_timestamp_tie_breaks_fail_closed() -> None:
    rows = [
        _row("approve", provider="codex", at=T0),
        _row("reject", provider="codex", at=T0),
        _row("approve", provider="gemini", at=T0),
    ]
    assert _gate(rows) == (False, "rejected_at_head")


def test_fq_p1_09_unattributable_reviewer_reject_vetoes() -> None:
    rows = [
        _row("reject", login="d-sorggeneralagent[bot]", at=T0),
        _row("approve", provider="codex", at=T1),
        _row("approve", provider="gemini", at=T2),
    ]
    assert _gate(rows) == (False, "rejected_at_head")


def test_fq_p1_10_verdict_case_and_whitespace_are_normalized() -> None:
    rows = [
        _row(" APPROVE ", provider="codex", at=T0),
        _row("\tApprove\n", provider="gemini", at=T1),
    ]
    assert _gate(rows) == (True, "family_quorum_met:google,openai")


# --- P1-2 / P2-1: model-aware attribution and provenance conflicts --------------


def test_fq_p1_11_router_author_self_approval_is_excluded_by_model() -> None:
    rows = [
        _row("approve", provider="cursor-agent", model="claude-sonnet-4-6", at=T0),
        _row("approve", provider="codex", model="gpt-5.4", at=T1),
    ]
    assert _gate(rows, author="openrouter-cli", author_model="anthropic/claude-opus-5-5") == (
        False,
        "family_quorum_short:1/2",
    )


def test_fq_p1_12_router_reviewers_attribute_through_their_model_slug() -> None:
    rows = [
        _row("approve", provider="ollama", model="qwen3-coder:latest", at=T0),
        _row("approve", provider="opencode", model="google/gemini-3-pro", at=T1),
    ]
    assert _gate(rows) == (True, "family_quorum_met:alibaba,google")


def test_fq_p1_13_router_same_vendor_models_deduplicate() -> None:
    rows = [
        _row("approve", provider="cline", model="openai/gpt-5.4", at=T0),
        _row("approve", provider="agy", model="gpt-5.3-codex", at=T1),
    ]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_fq_p1_14_router_missing_or_generic_model_fails_closed() -> None:
    rows = [
        _row("approve", provider="openrouter-cli", model="", at=T0),
        _row("approve", provider="ollama", model="auto", at=T1),
        _row("approve", provider="codex", at=T2),
    ]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_fq_p1_15_provider_model_conflict_fails_closed() -> None:
    rows = [
        _row("approve", provider="codex", model="anthropic/claude-opus-5-5", at=T0),
        _row("approve", provider="gemini", at=T1),
    ]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_fq_p2_01_fleet_provider_falls_back_to_login() -> None:
    rows = [
        _row("approve", provider="fleet", login="d-sorgcodexagent[bot]", at=T0),
        _row("approve", provider="gemini", at=T1),
    ]
    assert _gate(rows) == (True, "family_quorum_met:google,openai")


def test_fq_p2_02_conflicting_provider_and_login_fails_closed() -> None:
    rows = [
        _row("approve", provider="codex", login="d-sorgclaudeagent[bot]", at=T0),
        _row("approve", provider="gemini", at=T1),
    ]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


# --- P2-2: canonical freshness and clock-skew helper ----------------------------


def test_fq_p2_03_ttl_boundary_is_fresh_but_one_second_later_is_stale() -> None:
    rows = [
        _row("approve", provider="codex", at="2026-12-08T12:00:00+00:00"),
        _row("approve", provider="gemini", at="2026-12-08T11:59:59+00:00"),
    ]
    assert _gate(rows, ttl_hours=24) == (False, "family_quorum_short:1/2")


def test_fq_p2_04_future_clock_skew_beyond_five_minutes_is_rejected() -> None:
    rows = [
        _row("approve", provider="codex", at="2026-12-09T12:04:59+00:00"),
        _row("approve", provider="gemini", at="2026-12-09T12:05:01+00:00"),
    ]
    assert _gate(rows) == (False, "family_quorum_short:1/2")


def test_fq_p2_04b_governing_pass_also_rejects_future_dated_approve() -> None:
    from coordination.merge_shepherd_exact_head import pass_at_head

    ok, detail = pass_at_head(
        [_row("approve", provider="codex", at="2026-12-09T12:05:01+00:00")],
        pr=7,
        head_sha=HEAD,
        now=NOW,
    )
    assert (ok, detail) == (False, "stale_unverified")


@pytest.mark.parametrize("bad", [0, -5, True, False])
def test_fq_p2_05_invalid_ttl_hours_raises(bad: object) -> None:
    with pytest.raises(ValueError, match="ttl_hours"):
        _gate([_row(provider="codex")], ttl_hours=bad)  # type: ignore[arg-type]


def test_fq_p2_06_naive_now_raises() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        _gate([_row(provider="codex")], now=datetime(2026, 12, 9, 12, 0))


def test_fq_p2_07_bool_quorum_raises() -> None:
    with pytest.raises(ValueError, match="quorum"):
        _gate([_row(provider="codex")], quorum=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="quorum"):
        _eligibility([_row(provider="codex")], family_quorum=True)
    with pytest.raises(ValueError, match="quorum"):
        _eligibility([_row(provider="codex")], family_quorum=False)


def test_fq_p2_08_unknown_author_family_reported_before_passes_exist() -> None:
    assert _eligibility([], author_provider="", family_quorum=2) == ("no_approval", "unknown_author_family")
    assert _eligibility([], author_provider="fleet", family_quorum=2) == ("no_approval", "unknown_author_family")


# --- P2-3 / P2-4: human-authored policy and end-to-end threading -----------------


def test_fq_p2_09_unverified_human_author_fails_closed_but_sentinel_opts_in() -> None:
    rows = [_row(provider="codex"), _row(provider="gemini")]
    assert _gate(rows, author="", author_login="alice-human") == (False, "unknown_author_family")
    assert _gate(rows, author="human_verified") == (True, "family_quorum_met:google,openai")


def test_fq_p2_10_candidate_threads_author_model_into_the_gate() -> None:
    candidate = _candidate(
        (
            _row("approve", provider="codex", at=T0),
            _row("approve", provider="cursor-agent", model="claude-sonnet-4-6", at=T1),
        ),
        author_provider="openrouter-cli",
        author_model="anthropic/claude-opus-5-5",
        family_quorum=2,
    )
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.reason == IneligibleReason.NO_EXACT_HEAD_PASS
    assert decision.detail == "family_quorum_short:1/2"


# --- P3-1: cross-PR SHA scoping and N>=3 scaling ---------------------------------


def test_fq_p3_01_known_shas_are_scoped_to_the_same_pr() -> None:
    rows = [
        _row("approve", provider="codex", sha="a1b2c3d", at=T0),
        _row("approve", provider="gemini", sha="a1b2c3d", at=T1),
        _row("approve", provider="grok", sha="a1b2c3d" + "9" * 33, at=T0, pr=999),
    ]
    assert family_quorum_at_head(rows, pr=7, head_sha="a1b2c3d", author_provider="claude", quorum=2, now=NOW) == (
        True,
        "family_quorum_met:google,openai",
    )


def test_fq_p3_02_github_approved_never_bypasses_a_three_family_deficit() -> None:
    rows = [_row(provider="codex"), _row(provider="gemini")]
    assert _eligibility(rows, review_decision="APPROVED", author_provider="claude", family_quorum=3) == (
        "no_approval",
        "family_quorum_short:2/3",
    )
