"""Unit tests for independent exact-head review gating (#4315, #4323)."""

from __future__ import annotations

from shared_scripts.independent_exact_head_review import (
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
    head_sha_matches,
    independent_review_gate_active,
    independent_review_hold_reason,
    latest_independent_verdict_at_head,
    models_are_independent,
    parse_independent_review_comment,
    parse_issue_comments,
)

_AUTHOR = "agy-desk-001"
_REVIEWER = "antigravity-Brick-20261107-brick001"
_HEAD = "cccccccccccccccccccccccccccccccccccccccc"
_OLD_HEAD = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
_TYPO_HEAD = "ccccccdeadbeefcccccccccccccccccccccccc"  # differs from _HEAD inside the ≥7 prefix
_AGENT_LABELS = ("agent:cursor",)


def _independent_comment(
    verdict: str,
    sha: str,
    *,
    created_at: str = "2026-11-10T07:31:36Z",
    login: str = RUNNER_DASHBOARD_BOT_LOGIN,
    reviewer: str = _REVIEWER,
) -> dict[str, str | dict[str, str]]:
    body = (
        f"### {INDEPENDENT_REVIEW_MARKER} (`seat` / `{reviewer}`) — "
        f"Verdict: `{verdict} @{sha}`\n\n"
        f"- **Verdict:** **`{verdict} @{sha}`**\n"
    )
    return {"body": body, "created_at": created_at, "user": {"login": login}}


def test_fix_needed_on_head_blocks() -> None:
    reviews = parse_issue_comments([_independent_comment("FIX-NEEDED", _HEAD)])
    reasons = independent_review_hold_reason(
        reviews,
        head_sha=_HEAD,
        author_model=_AUTHOR,
    )
    assert reasons and "FIX-NEEDED" in reasons[0]


def test_stale_fix_needed_does_not_block_when_pass_on_new_head() -> None:
    reviews = parse_issue_comments(
        [
            _independent_comment("FIX-NEEDED", _OLD_HEAD, created_at="2026-11-10T07:00:00Z"),
            _independent_comment("PASS", _HEAD, created_at="2026-11-10T08:00:00Z"),
        ]
    )
    reasons = independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR)
    assert reasons == []
    verdict, _ = latest_independent_verdict_at_head(reviews, head_sha=_HEAD, author_model=_AUTHOR)
    assert verdict == "PASS"


def test_pass_at_head_allows_merge() -> None:
    reviews = parse_issue_comments([_independent_comment("PASS", _HEAD)])
    assert independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR) == []


def test_missing_verdict_at_head_fails_closed_for_agent_prs() -> None:
    reasons = independent_review_hold_reason(
        [],
        head_sha=_HEAD,
        author_model=_AUTHOR,
        labels=_AGENT_LABELS,
    )
    assert reasons and "no independent exact-head verdict" in reasons[0]


def test_gate_inactive_without_agent_or_reviews() -> None:
    assert not independent_review_gate_active([], author_model="", labels=())
    assert independent_review_hold_reason([], head_sha=_HEAD, author_model="", labels=()) == []


def test_inactive_gate_skip_does_not_fail_open_for_agent_labeled_prs() -> None:
    """Signal 5 off for human PRs; agent labels still activate the gate and block without a verdict."""
    reasons = independent_review_hold_reason(
        [],
        head_sha=_HEAD,
        author_model="",
        labels=_AGENT_LABELS,
    )
    assert reasons and "cannot be verified" in reasons[0]


def test_inactive_gate_skips_signal5_without_head_sha() -> None:
    """Skipping Signal 5 when the gate is inactive does not bypass agent-PR gating elsewhere."""
    assert independent_review_hold_reason([], head_sha="", author_model="", labels=()) == []


def test_active_gate_holds_when_head_sha_unknown() -> None:
    reasons = independent_review_hold_reason(
        [],
        head_sha="",
        author_model=_AUTHOR,
        labels=_AGENT_LABELS,
    )
    assert reasons and "head SHA is unknown" in reasons[0]


def test_active_gate_blocks_when_only_untrusted_verdict_comments() -> None:
    """Untrusted fleet-bot verdict comments do not satisfy an active gate (#4323)."""
    reviews = parse_issue_comments([_independent_comment("PASS", _HEAD, login="d-sorggeneralagent[bot]")])
    assert reviews == []
    reasons = independent_review_hold_reason(
        reviews,
        head_sha=_HEAD,
        author_model=_AUTHOR,
        labels=_AGENT_LABELS,
    )
    assert reasons and "no independent exact-head verdict" in reasons[0]


def test_same_model_review_is_never_accepted() -> None:
    body = f"### {INDEPENDENT_REVIEW_MARKER} (`x` / `{_AUTHOR}`) — Verdict: `FIX-NEEDED @{_HEAD}`"
    parsed = parse_independent_review_comment(body)
    assert parsed is not None
    assert not models_are_independent(_AUTHOR, parsed.reviewer_model)
    reasons = independent_review_hold_reason(
        [parsed],
        head_sha=_HEAD,
        author_model=_AUTHOR,
    )
    assert reasons and "no independent exact-head verdict" in reasons[0]


def test_head_sha_matches_accepts_short_prefix() -> None:
    assert head_sha_matches("ccccccc", _HEAD)


def test_guard_ignores_generalagent_verdict_comments() -> None:
    row = _independent_comment("PASS", _HEAD, login="d-sorggeneralagent[bot]")
    assert parse_issue_comments([row]) == []


def test_guard_accepts_runner_dashboard_bot_author() -> None:
    row = _independent_comment("PASS", _HEAD, login=RUNNER_DASHBOARD_BOT_LOGIN)
    reviews = parse_issue_comments([row])
    assert len(reviews) == 1
    assert independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR) == []


def test_fix_needed_citing_unknown_sha_holds_despite_later_pass() -> None:
    """A blocking verdict pinned to a SHA the PR never had cannot be retired by a push."""
    reviews = parse_issue_comments(
        [
            _independent_comment("FIX-NEEDED", _TYPO_HEAD, created_at="2026-11-10T07:00:00Z"),
            _independent_comment("PASS", _HEAD, created_at="2026-11-10T08:00:00Z"),
        ]
    )
    reasons = independent_review_hold_reason(
        reviews, head_sha=_HEAD, author_model=_AUTHOR, known_shas=(_HEAD, _OLD_HEAD)
    )
    assert reasons, "the typo'd objection must not vanish behind the later PASS"
    assert _TYPO_HEAD in reasons[0] and "FIX-NEEDED" in reasons[0]


def test_fix_needed_alone_citing_unknown_sha_reports_the_typo_not_absence() -> None:
    """The hold must name the unbindable verdict, not claim nobody reviewed."""
    reviews = parse_issue_comments([_independent_comment("FIX-NEEDED", _TYPO_HEAD)])
    reasons = independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR, known_shas=(_HEAD,))
    assert reasons and _TYPO_HEAD in reasons[0]
    assert "no independent exact-head verdict" not in reasons[0]


def test_fix_needed_at_recorded_head_history_still_clears() -> None:
    """A stale objection that matches a known past head keeps its existing self-clear."""
    reviews = parse_issue_comments(
        [
            _independent_comment("FIX-NEEDED", _OLD_HEAD, created_at="2026-11-10T07:00:00Z"),
            _independent_comment("PASS", _HEAD, created_at="2026-11-10T08:00:00Z"),
        ]
    )
    assert (
        independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR, known_shas=(_HEAD, _OLD_HEAD))
        == []
    )


def test_short_cited_sha_bound_to_head_history_is_not_flagged() -> None:
    reviews = parse_issue_comments(
        [
            _independent_comment("FIX-NEEDED", _OLD_HEAD[:8], created_at="2026-11-10T07:00:00Z"),
            _independent_comment("PASS", _HEAD, created_at="2026-11-10T08:00:00Z"),
        ]
    )
    assert (
        independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR, known_shas=(_HEAD, _OLD_HEAD))
        == []
    )


def test_unbound_verdict_check_is_inert_without_known_shas() -> None:
    """Callers that cannot read the PR head history keep the pre-existing semantics."""
    reviews = parse_issue_comments(
        [
            _independent_comment("FIX-NEEDED", _TYPO_HEAD, created_at="2026-11-10T07:00:00Z"),
            _independent_comment("PASS", _HEAD, created_at="2026-11-10T08:00:00Z"),
        ]
    )
    assert independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR) == []


def test_pass_citing_unknown_sha_never_arms_and_adds_no_new_hold() -> None:
    reviews = parse_issue_comments([_independent_comment("PASS", _TYPO_HEAD)])
    reasons = independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR, known_shas=(_HEAD,))
    assert reasons == ["no independent exact-head verdict at current head (no_independent_verdict_at_head)"]


def test_same_model_unbound_fix_needed_is_not_an_objection() -> None:
    """A typo'd FIX-NEEDED from the author's own model was never eligible to bind either."""
    reviews = parse_issue_comments([_independent_comment("FIX-NEEDED", _TYPO_HEAD, reviewer=_AUTHOR)])
    reasons = independent_review_hold_reason(reviews, head_sha=_HEAD, author_model=_AUTHOR, known_shas=(_HEAD,))
    assert reasons == ["no independent exact-head verdict at current head (no_independent_verdict_at_head)"]
