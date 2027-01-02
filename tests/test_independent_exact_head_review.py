"""Unit tests for independent exact-head review gating (#4315, #4323, #4818)."""

from __future__ import annotations

import time
from dataclasses import replace
from functools import partial
from itertools import permutations

import pytest

from backend.coordination.merge_shepherd_exact_head import _APPROVED_HEAD_DECLARATION
from shared_scripts.independent_exact_head_review import (
    _HEAD_DECLARATION,
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
    IndependentHeadReview,
    author_model_from_login,
    contributors_from_commits,
    head_sha_matches,
    independent_review_gate_active,
    independent_review_hold_reason,
    latest_independent_verdict_at_head,
    models_are_independent,
    parse_github_reviews,
    parse_independent_review_comment,
    parse_issue_comments,
    resolve_author_model,
    unresolved_veto_at_head,
    verdict_is_independent,
    withdrawn_reviewer_models,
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


def test_author_model_from_login_infers_fleet_bots_and_ignores_others() -> None:
    assert author_model_from_login("d-sorgclaudeagent[bot]") == "claude"
    assert author_model_from_login(" D-SorgCodexAgent[bot] ") == "codex"
    assert author_model_from_login("d-sorggeminiagent[bot]") == "gemini"
    assert author_model_from_login("d-sorgcursoragent[bot]") == "cursor"
    assert author_model_from_login("d-sorgagyagent[bot]") == "agy"
    assert author_model_from_login("d-sorggeneralagent[bot]") == "general"
    assert author_model_from_login("d-sorg-runner-dashboard[bot]") == ""
    assert author_model_from_login("d-sorg-jules[bot]") == ""
    assert author_model_from_login("codex-scheduled-tasks[bot]") == "codex"
    assert author_model_from_login("dependabot[bot]") == ""
    assert author_model_from_login("github-actions[bot]") == ""
    assert author_model_from_login("dieterolson") == ""
    assert author_model_from_login("") == ""


def test_author_model_from_login_rejects_non_str() -> None:
    import pytest

    with pytest.raises(TypeError):
        author_model_from_login(None)  # type: ignore[arg-type]


def test_resolve_author_model_precedence_labels_then_commits_then_login() -> None:
    assert (
        resolve_author_model(
            labels=["agent-model:claude-opus-4-6"],
            commit_messages=["feat: x\n\nModel: gpt-5.3-codex"],
            author_login="d-sorggeminiagent[bot]",
        )
        == "claude-opus-4-6"
    )
    assert (
        resolve_author_model(
            labels=["bug"],
            commit_messages=["feat: x\n\nModel: gpt-5.3-codex"],
            author_login="d-sorgclaudeagent[bot]",
        )
        == "gpt-5.3-codex"
    )
    assert (
        resolve_author_model(
            labels=["bug"],
            commit_messages=["feat: plain commit"],
            author_login="d-sorgclaudeagent[bot]",
        )
        == "claude"
    )
    assert resolve_author_model(labels=[], commit_messages=[], author_login="dieterolson") == ""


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


# ---------------------------------------------------- withdrawal identity per publisher (#4818)

#: The head PR #4805 sat on while the defect below was relayed and then confirmed by review.
_RD4805_HEAD = "bbe2c18a86b51121a9ca894cca913b93e101aba3"  # pragma: allowlist secret
_CLAUDE_BOT = "d-sorgclaudeagent[bot]"
_GEMINI_BOT = "d-sorggeminiagent[bot]"
#: The model token Claude signed its own RD#4805 verdicts with.
_CLAUDE_MODEL = "claude-sonnet-4-6"
#: PR #4805's author lane; ``d-sorgcodexagent[bot]`` declares an openai family.
_RD4805_AUTHOR = "codex-og-rd-4804"


def _published(
    verdict: str,
    *,
    login: str,
    model: str,
    created_at: str,
    sha: str = _RD4805_HEAD,
    session: str = "rd4805-review-1227",
) -> dict[str, object]:
    """One verdict in the shape the fleet reviewer Apps really publish.

    Mirrors comments 7291414666/7293247022 on PR #4805: the marker heading names the
    reviewer model and the body ends in ``<VERDICT> @<sha>``, which is all the gate reads.
    """
    body = (
        f"## {INDEPENDENT_REVIEW_MARKER} ({session} / `{model}`)\n\n"
        f"**Head SHA:** `{sha}`\n\n"
        f"Verdict: `{verdict} @{sha}`\n"
    )
    return {"body": body, "created_at": created_at, "user": {"login": login}}


def test_a_later_withdrawal_by_another_bot_does_not_resurrect_a_retired_veto() -> None:
    """The relay's reproduction at ``bbe2c18a``: Claude objects, Claude withdraws, Gemini withdraws last.

    Withdrawal bookkeeping keyed on the model token alone, so Gemini's later record overwrote
    Claude's. ``_veto_is_retired`` then refused to retire an objection whose own retraction it
    could no longer find, and no push could clear the head either: a reviewer that answered its
    objection was locked out permanently (#4818).
    """
    reviews = parse_issue_comments(
        [
            _published("FIX-NEEDED", login=_CLAUDE_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T20:44:56Z"),
            _published("WITHDRAWN", login=_CLAUDE_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T21:20:00Z"),
            _published("WITHDRAWN", login=_GEMINI_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T22:01:52Z"),
            _published("PASS", login=_GEMINI_BOT, model="gemini-3.8-flash", created_at="2026-11-30T22:10:00Z"),
        ]
    )
    assert [row.verdict for row in reviews] == ["FIX-NEEDED", "WITHDRAWN", "WITHDRAWN", "PASS"]
    assert unresolved_veto_at_head(reviews, head_sha=_RD4805_HEAD) is None
    assert independent_review_hold_reason(reviews, head_sha=_RD4805_HEAD, author_model=_RD4805_AUTHOR) == []


def test_another_bots_withdrawal_retires_no_veto_at_all() -> None:
    """The fail-open half: a retraction from a bot that never objected must not clear the model.

    ``withdrawn_reviewer_models`` feeds ``automerge_guard._conflicting_verdict_reasons``, so a set
    that names a model any trusted bot retracted drops the standing objection out of the guard's
    conflict bookkeeping and lets the earlier PASS govern the head.
    """
    reviews = parse_issue_comments(
        [
            _published("FIX-NEEDED", login=_CLAUDE_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T21:47:19Z"),
            _published("WITHDRAWN", login=_GEMINI_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T22:01:52Z"),
        ]
    )
    assert unresolved_veto_at_head(reviews, head_sha=_RD4805_HEAD) is not None
    assert withdrawn_reviewer_models(reviews, head_sha=_RD4805_HEAD) == frozenset()


def test_rd4805_thread_replay_rejects_deterministically_in_record_order() -> None:
    """Replay RD#4805: Claude's earlier PASS, Claude's later same-head BLOCKED, Gemini's retraction.

    The standing objection must govern whatever order GitHub returns the page in, and the replay
    must be repeatable: same verdict, same withdrawal bookkeeping, every time.
    """
    comments = [
        _published("PASS", login=_CLAUDE_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T20:44:56Z"),
        _published("BLOCKED", login=_CLAUDE_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T21:47:19Z"),
        _published("WITHDRAWN", login=_GEMINI_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T22:01:52Z"),
    ]
    observed: set[tuple[object, frozenset[str]]] = set()
    for _ in range(3):
        for order in permutations(comments):
            reviews = parse_issue_comments(list(order))
            verdict, _link = latest_independent_verdict_at_head(
                reviews, head_sha=_RD4805_HEAD, author_model=_RD4805_AUTHOR
            )
            observed.add((verdict, withdrawn_reviewer_models(reviews, head_sha=_RD4805_HEAD)))
            reasons = independent_review_hold_reason(reviews, head_sha=_RD4805_HEAD, author_model=_RD4805_AUTHOR)
            assert reasons == [f"independent exact-head review is BLOCKED at {_RD4805_HEAD}"]
    assert observed == {("BLOCKED", frozenset())}


def test_withdrawal_retirement_does_not_depend_on_which_record_was_read_first() -> None:
    """Two bots retract the same model token in the same second: the owner's retraction still counts.

    A model-only key breaks ties by insertion order, so the very first page order decided whether
    the objection survived; identity-aware keys make the outcome independent of arrival order.
    """
    records = [
        _published("FIX-NEEDED", login=_CLAUDE_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T21:47:19Z"),
        _published("WITHDRAWN", login=_CLAUDE_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T22:00:00Z"),
        _published("WITHDRAWN", login=_GEMINI_BOT, model=_CLAUDE_MODEL, created_at="2026-11-30T22:00:00Z"),
    ]
    for order in permutations(records):
        reviews = parse_issue_comments(list(order))
        assert unresolved_veto_at_head(reviews, head_sha=_RD4805_HEAD) is None
        assert withdrawn_reviewer_models(reviews, head_sha=_RD4805_HEAD) == frozenset({_CLAUDE_MODEL})


def test_a_retraction_with_no_recorded_publisher_still_retires_by_model_only() -> None:
    """Pre-#4804 verdict rows carry no publisher login; the model-only fallback must survive."""
    reviews = [
        IndependentHeadReview(
            verdict="FIX-NEEDED",
            head_sha=_RD4805_HEAD,
            reviewer_model=_CLAUDE_MODEL,
            created_at="2026-11-30T21:47:19Z",
            reviewer_login=_CLAUDE_BOT,
        ),
        IndependentHeadReview(
            verdict="WITHDRAWN",
            head_sha=_RD4805_HEAD,
            reviewer_model=_CLAUDE_MODEL,
            created_at="2026-11-30T22:00:00Z",
        ),
    ]
    assert unresolved_veto_at_head(reviews, head_sha=_RD4805_HEAD) is None
    assert withdrawn_reviewer_models(reviews, head_sha=_RD4805_HEAD) == frozenset({_CLAUDE_MODEL})


def test_quoted_marker_does_not_split_model_from_verdict_and_head() -> None:
    """Model, verdict, and head come from the same marker block (RM #3140 / RD #4836).

    A relay that quotes an earlier canonical review and then appends PASS used to
    keep the first model and the last verdict, so Signal 5 attributed the PASS to
    the quoted model and refused the head.
    """
    quoted = f"### {INDEPENDENT_REVIEW_MARKER} (`review-arm` / `qwen3.8-flash`) — Verdict: `FIX-NEEDED @{_OLD_HEAD}`\n"
    appended = f"### {INDEPENDENT_REVIEW_MARKER} (`review-arm` / `{_REVIEWER}`) — Verdict: `PASS @{_HEAD}`\n"
    parsed = parse_independent_review_comment(f"relay prose\n\n{quoted}\n\n{appended}")
    assert parsed is not None
    assert (parsed.reviewer_model, parsed.verdict, parsed.head_sha) == (_REVIEWER, "PASS", _HEAD)


def _abort_comment(
    sha: str,
    *,
    created_at: str = "2026-11-10T07:45:00Z",
    login: str = RUNNER_DASHBOARD_BOT_LOGIN,
    failure_class: str = "submodule_init",
) -> dict[str, str | dict[str, str]]:
    """A code-reviewer run that could not review because infrastructure failed."""
    body = (
        f"### {INDEPENDENT_REVIEW_MARKER} — review aborted before a verdict\n\n"
        f"- **Verdict:** **`REVIEW-ABORTED @{sha}`**\n"
        f"- **Failure class:** `{failure_class}`\n"
    )
    return {"body": body, "created_at": created_at, "user": {"login": login}}


def _barrier_hold(reviews: list[IndependentHeadReview], **context: str) -> list[str]:
    return independent_review_hold_reason(reviews, head_sha=_HEAD, **context)


def test_review_aborted_barrier_parses_as_its_own_verdict() -> None:
    """It binds at its own head, holds there, and never becomes a standing veto."""
    reviews = parse_issue_comments([_abort_comment(_HEAD)])
    assert [(row.verdict, row.head_sha) for row in reviews] == [("REVIEW-ABORTED", _HEAD)]
    assert _barrier_hold(reviews, author_model=_AUTHOR)
    assert unresolved_veto_at_head(reviews, head_sha=_HEAD, author_model=_AUTHOR) is None


@pytest.mark.parametrize("author_model", ["", _AUTHOR])
def test_review_aborted_barrier_holds_whatever_is_known_about_the_author(author_model: str) -> None:
    reasons = _barrier_hold(parse_issue_comments([_abort_comment(_HEAD)]), author_model=author_model)
    assert reasons and "REVIEW-ABORTED" in reasons[0]


@pytest.mark.parametrize(
    "comments",
    [
        # The fail-open (#4992): a stale PASS recorded before an infra abort armed the PR.
        [("PASS", "2026-11-10T07:00:00Z"), ("ABORT", "2026-11-10T07:45:00Z")],
        # A later abort re-imposes a barrier an earlier PASS had cleared.
        [
            ("ABORT", "2026-11-10T07:45:00Z"),
            ("PASS", "2026-11-10T08:30:00Z"),
            ("ABORT", "2026-11-10T09:15:00Z"),
        ],
    ],
)
def test_a_barrier_holds_over_a_stale_or_already_cleared_pass(comments: list[tuple[str, str]]) -> None:
    reviews = parse_issue_comments(
        [
            _abort_comment(_HEAD, created_at=stamp)
            if kind == "ABORT"
            else _independent_comment("PASS", _HEAD, created_at=stamp)
            for kind, stamp in comments
        ]
    )
    reasons = _barrier_hold(reviews, author_model=_AUTHOR)
    assert reasons and "REVIEW-ABORTED" in reasons[0]


def test_an_unparseable_abort_timestamp_fails_closed() -> None:
    reviews = parse_issue_comments(
        [
            _abort_comment(_HEAD, created_at=""),
            _independent_comment("PASS", _HEAD, created_at="2026-11-10T08:30:00Z"),
        ]
    )
    assert _barrier_hold(reviews, author_model=_AUTHOR)


def test_a_pass_at_the_same_instant_does_not_clear_the_barrier() -> None:
    stamp = "2026-11-10T07:45:00Z"
    reviews = parse_issue_comments(
        [
            _abort_comment(_HEAD, created_at=stamp),
            _independent_comment("PASS", _HEAD, created_at=stamp),
        ]
    )
    assert _barrier_hold(reviews, author_model=_AUTHOR)


def test_an_abort_at_another_head_does_not_hold_the_current_head() -> None:
    reviews = parse_issue_comments(
        [
            _abort_comment(_OLD_HEAD),
            _independent_comment("PASS", _HEAD, created_at="2026-11-10T08:30:00Z"),
        ]
    )
    assert _barrier_hold(reviews, author_model=_AUTHOR) == []


@pytest.mark.parametrize(
    ("author_model", "author_login", "login", "reviewer"),
    [
        (_AUTHOR, "", RUNNER_DASHBOARD_BOT_LOGIN, _REVIEWER),
        ("", "d-sorgcodexagent[bot]", "d-sorgclaudeagent[bot]", "claude-opus-4-5"),
    ],
)
def test_a_strictly_later_independent_pass_clears_the_barrier(
    author_model: str, author_login: str, login: str, reviewer: str
) -> None:
    reviews = parse_issue_comments(
        [
            _abort_comment(_HEAD, created_at="2026-11-10T07:45:00Z"),
            _independent_comment("PASS", _HEAD, created_at="2026-11-10T08:30:00Z", login=login, reviewer=reviewer),
        ]
    )
    assert _barrier_hold(reviews, author_model=author_model, author_login=author_login) == []


def test_same_provider_lane_pass_does_not_clear_the_barrier() -> None:
    reviews = parse_issue_comments(
        [
            _abort_comment(_HEAD, created_at="2026-11-10T07:45:00Z"),
            _independent_comment(
                "PASS",
                _HEAD,
                created_at="2026-11-10T08:30:00Z",
                login="d-sorgcodexagent[bot]",
                reviewer="gpt-6.1-sol",
            ),
        ]
    )
    reasons = _barrier_hold(reviews, author_model="", author_login="d-sorgcodexagent[bot]")
    assert reasons and "REVIEW-ABORTED" in reasons[0]


def _rest_review(
    review_id: int,
    state: str,
    *,
    submitted_at: str,
    login: str = "d-sorgclaudeagent[bot]",
    body: str = "",
    sha: str = _HEAD,
) -> dict[str, object]:
    return {
        "id": review_id,
        "state": state,
        "commit_id": sha,
        "submitted_at": submitted_at,
        "body": body,
        "html_url": f"https://example.test/reviews/{review_id}",
        "user": {"login": login},
    }


def _approve_by_claude() -> dict[str, object]:
    return _rest_review(
        2,
        "APPROVED",
        submitted_at="2026-12-19T19:00:00Z",
        body=f"Head: {_HEAD}\n\nVerdict: APPROVE.",
    )


def test_later_same_reviewer_approved_supersedes_earlier_changes_requested() -> None:
    reviews = parse_github_reviews(
        [
            _rest_review(1, "CHANGES_REQUESTED", submitted_at="2026-12-19T18:00:00Z", body="FIX-NEEDED"),
            _approve_by_claude(),
        ]
    )
    assert any(row.verdict == "PASS" for row in reviews)
    assert unresolved_veto_at_head(reviews, head_sha=_HEAD) is None
    reasons = independent_review_hold_reason(reviews, head_sha=_HEAD, author_model="", labels=[])
    assert not any("FIX-NEEDED" in reason for reason in reasons)


def test_other_reviewer_changes_requested_still_blocks_after_approve() -> None:
    reviews = parse_github_reviews(
        [
            _rest_review(
                1,
                "CHANGES_REQUESTED",
                submitted_at="2026-12-19T18:00:00Z",
                login="d-sorgcodexagent[bot]",
                body="FIX-NEEDED",
            ),
            _approve_by_claude(),
        ]
    )
    assert unresolved_veto_at_head(reviews, head_sha=_HEAD) is not None
    reasons = independent_review_hold_reason(reviews, head_sha=_HEAD, author_model="", labels=[])
    assert any("FIX-NEEDED" in reason for reason in reasons)


def test_pr5189_phrasing_approve_yields_pass_and_supersedes_same_reviewer_veto() -> None:
    """PR 5189 review 6425764615 phrasing (#5192/#5193): 'Exact-head re-review at `<short>`'
    and 'Head is still `<short>`' declare the head for a trailing 'Verdict: APPROVE.'."""
    short = _HEAD[:8]
    body = (
        f"Exact-head re-review at `{short}` (lane claude-lane-3391).\n\n"
        f"- Head is still `{short}`, the commit reviewed. The code is unchanged.\n\n"
        "Verdict: APPROVE."
    )
    reviews = parse_github_reviews(
        [
            _rest_review(1, "CHANGES_REQUESTED", submitted_at="2026-12-19T18:00:00Z", body="FIX-NEEDED"),
            _rest_review(2, "APPROVED", submitted_at="2026-12-19T19:00:00Z", body=body),
        ]
    )
    assert any(row.verdict == "PASS" and row.head_sha == _HEAD for row in reviews)
    assert unresolved_veto_at_head(reviews, head_sha=_HEAD) is None


def test_pr5189_phrasing_declared_head_must_match_commit_id() -> None:
    short = _OLD_HEAD[:8]
    body = f"Exact-head re-review at `{short}`.\n\n- Head is still `{short}`.\n\nVerdict: APPROVE."
    reviews = parse_github_reviews(
        [_rest_review(2, "APPROVED", submitted_at="2026-12-19T19:00:00Z", body=body, sha=_HEAD)]
    )
    assert not any(row.verdict == "PASS" for row in reviews)


def test_later_changes_requested_after_approve_by_same_reviewer_still_blocks() -> None:
    reviews = parse_github_reviews(
        [
            _rest_review(
                1,
                "APPROVED",
                submitted_at="2026-12-19T18:00:00Z",
                body=f"Head: {_HEAD}\n\nVerdict: APPROVE.",
            ),
            _rest_review(2, "CHANGES_REQUESTED", submitted_at="2026-12-19T19:00:00Z", body="FIX-NEEDED"),
        ]
    )
    assert unresolved_veto_at_head(reviews, head_sha=_HEAD) is not None
    reasons = independent_review_hold_reason(reviews, head_sha=_HEAD, author_model="", labels=[])
    assert any("FIX-NEEDED" in reason for reason in reasons)


@pytest.mark.parametrize(
    "pattern",
    [_HEAD_DECLARATION, _APPROVED_HEAD_DECLARATION],
    ids=["shared", "merge-shepherd"],
)
@pytest.mark.parametrize(
    "payload",
    [
        "head" + " is still" * 30 + "!",
        "head" + "  is" * 30 + "!",
        "head",
    ],
)
def test_head_declaration_patterns_return_promptly_on_repeated_prose(pattern, payload) -> None:
    """ReDoS regression (#5193 review): the unbounded filler loop backtracked
    exponentially on repeated prose; matching must stay linear."""
    start = time.perf_counter()
    assert pattern.search(payload) is None
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize(
    "pattern",
    [_HEAD_DECLARATION, _APPROVED_HEAD_DECLARATION],
    ids=["shared", "merge-shepherd"],
)
@pytest.mark.parametrize(
    "text",
    [
        "Head is still `{sha}`.",
        "Exact-head re-review at `{sha}`.",
        "Head SHA: {sha}",
        "head remains still {sha}",
        "head unchanged {sha}",
    ],
)
def test_head_declaration_patterns_still_match_existing_phrasings(pattern, text) -> None:
    match = pattern.search(text.format(sha=_HEAD))
    assert match is not None
    assert match.group("sha").lower() == _HEAD


# --------------------------------------------------------------------------
# #5336: independence is judged against every contributor, not one author model
# --------------------------------------------------------------------------

_CLAUDE_BOT = "d-sorgclaudeagent[bot]"
_CODEX_BOT = "d-sorgcodexagent[bot]"
_GEMINI_BOT = "d-sorggeminiagent[bot]"


def _contributor_pass(*, model: str, login: str) -> IndependentHeadReview:
    return IndependentHeadReview(
        verdict="PASS",
        head_sha=_HEAD,
        reviewer_model=model,
        created_at="2026-11-10T08:00:00Z",
        reviewer_login=login,
    )


def test_identical_bare_model_ids_do_not_disqualify() -> None:
    """#5692: an identical model string no longer disqualifies a fresh reviewer."""
    row = _contributor_pass(model="gemini-4-neon-high", login=_CLAUDE_BOT)
    assert verdict_is_independent(row, "gemini-4-neon-high") is True


def test_contributors_from_commits_keeps_an_earlier_lane_and_skips_base_merges() -> None:
    commits = [
        {
            "sha": "1" * 40,
            "author": {"login": _CLAUDE_BOT},
            "parents": [{"sha": "0" * 40}],
            "commit": {"message": "feat: claude slice\n\nModel: claude-opus-5-5"},
        },
        {
            "sha": "2" * 40,
            "author": {"login": _CODEX_BOT},
            "parents": [{"sha": "1" * 40}, {"sha": "0" * 40}],
            "commit": {"message": "Merge branch 'main'\n\nAgent-Id: codex"},
        },
        {
            "sha": _HEAD,
            "author": {"login": _CODEX_BOT},
            "parents": [{"sha": "2" * 40}],
            "commit": {"message": "fix: codex follow-up\n\nAgent-Id: codex"},
        },
    ]
    assert [(c.login, c.model) for c in contributors_from_commits(commits)] == [
        (_CLAUDE_BOT, "claude-opus-5-5"),
        (_CODEX_BOT, "codex"),
    ]


def test_an_earlier_contributors_pass_is_not_independent_whatever_the_latest_trailer_says() -> None:
    contributors = contributors_from_commits(
        [
            {
                "sha": "1" * 40,
                "author": {"login": _CLAUDE_BOT},
                "commit": {"message": "feat: claude slice\n\nModel: claude-opus-5-5"},
            },
            {
                "sha": _HEAD,
                "author": {"login": _CODEX_BOT},
                "commit": {"message": "fix: codex follow-up\n\nAgent-Id: codex"},
            },
        ]
    )
    row = _contributor_pass(model="claude-opus-5-5", login=_CLAUDE_BOT)
    assert verdict_is_independent(row, "codex", contributors=contributors) is False
    reasons = independent_review_hold_reason([row], head_sha=_HEAD, author_model="codex", contributors=contributors)
    assert reasons and "no independent exact-head verdict" in reasons[0]
    verdict, _detail = latest_independent_verdict_at_head(
        [row], head_sha=_HEAD, author_model="codex", contributors=contributors
    )
    assert verdict is None


def test_a_contributor_is_matched_by_login_or_authoring_session() -> None:
    """#5692: model and provider family no longer match a contributor."""
    by_login = contributors_from_commits(
        [{"sha": "1" * 40, "author": {"login": _CLAUDE_BOT}, "commit": {"message": "feat: no trailer"}}]
    )
    assert (
        verdict_is_independent(
            _contributor_pass(model="gpt-6.1-sol", login=_CLAUDE_BOT), "codex", contributors=by_login
        )
        is False
    )
    by_model = contributors_from_commits(
        [{"sha": "1" * 40, "author": {"login": _CODEX_BOT}, "commit": {"message": "feat: x\n\nModel: gpt-6.1-sol"}}]
    )
    assert (
        verdict_is_independent(
            _contributor_pass(model="gpt-6.1-sol", login=_GEMINI_BOT), "claude", contributors=by_model
        )
        is True
    )
    by_family = contributors_from_commits(
        [{"sha": "1" * 40, "author": {"login": _CODEX_BOT}, "commit": {"message": "feat: x\n\nAgent-Id: codex"}}]
    )
    assert (
        verdict_is_independent(
            _contributor_pass(model="gpt-6.1-sol", login=_GEMINI_BOT), "claude", contributors=by_family
        )
        is True
    )
    by_session = contributors_from_commits(
        [
            {
                "sha": "1" * 40,
                "author": {"login": _CODEX_BOT},
                "commit": {"message": "feat: x\n\nAgent-Session: lane-author-1"},
            }
        ]
    )
    authoring = replace(
        _contributor_pass(model="gpt-6.1-sol", login=_GEMINI_BOT),
        reviewer_sessions=frozenset({"lane-author-1"}),
    )
    assert verdict_is_independent(authoring, "claude", contributors=by_session) is False


def _claude_slice_contributors() -> list:
    return contributors_from_commits(
        [{"sha": "1" * 40, "author": {"login": _CLAUDE_BOT}, "commit": {"message": "feat: no trailer"}}]
    )


def test_a_contributors_objection_still_holds_over_an_outside_pass() -> None:
    """#5336 narrows who may approve; it must never narrow who may object."""
    veto = IndependentHeadReview(
        verdict="FIX-NEEDED",
        head_sha=_HEAD,
        reviewer_model="claude-opus-5-5",
        created_at="2026-11-10T07:00:00Z",
        reviewer_login=_CLAUDE_BOT,
    )
    identical_id = replace(veto, reviewer_model="codex")
    assert unresolved_veto_at_head([identical_id], head_sha=_HEAD, author_model="codex") == identical_id
    rows = [veto, _contributor_pass(model="gemini-4-neon-high", login=_GEMINI_BOT)]
    verdict, _detail = latest_independent_verdict_at_head(
        rows, head_sha=_HEAD, author_model="codex", contributors=_claude_slice_contributors()
    )
    assert verdict == "FIX-NEEDED"


def test_a_contributors_pass_holds_when_no_author_model_resolves() -> None:
    """#5336: the unknown-author fallback (#4954) must also refuse a contributor."""
    contributors = _claude_slice_contributors()
    own = _contributor_pass(model="claude-opus-5-5", login=_CLAUDE_BOT)
    outside = _contributor_pass(model="gemini-4-neon-high", login=_GEMINI_BOT)
    hold = partial(
        independent_review_hold_reason,
        head_sha=_HEAD,
        author_model="",
        author_login="a-human",
        contributors=contributors,
    )
    assert hold([own])
    assert hold([outside]) == []


# --- #5337 post-review: malformed/unidentifiable commit history fails closed ---


def _valid_row(
    sha: str = "1" * 40, login: str = _CLAUDE_BOT, message: str = "feat: x\n\nModel: claude-opus-5-5"
) -> dict:
    return {
        "sha": sha,
        "author": {"login": login},
        "parents": [{"sha": "0" * 40}],
        "commit": {"message": message, "committer": {"date": "2020-01-01T00:00:00Z"}, "tree": {"sha": "e" * 40}},
    }


@pytest.mark.parametrize(
    "commits",
    [
        [],
        ["bad-row"],
        [{"foo": "bar"}],
        [{"sha": "1" * 40, "author": "not-a-dict", "commit": "not-a-dict"}],
        [{"sha": "1" * 40, "author": None, "commit": {"message": "fix: unattributed"}, "parents": [{"sha": "0" * 40}]}],
        [{"sha": "", "author": {"login": _CLAUDE_BOT}, "commit": {"message": "feat: x"}}],
        [{"sha": "1" * 40, "author": {"login": 42}, "commit": {"message": "feat: x"}}],
        [{"sha": "1" * 40, "author": {"login": _CLAUDE_BOT}, "commit": {"message": None}}],
    ],
)
def test_contributors_from_commits_rejects_malformed_history(commits: object) -> None:
    with pytest.raises(ValueError):
        contributors_from_commits(commits)  # type: ignore[arg-type]


def test_contributors_from_commits_requires_the_named_head() -> None:
    with pytest.raises(ValueError, match="head"):
        contributors_from_commits([_valid_row()], head_sha="a" * 40)
    assert contributors_from_commits([_valid_row(sha="a" * 40)], head_sha="a" * 40)


def test_a_conflict_resolution_merge_is_a_contributor() -> None:
    merge = {
        "sha": "2" * 40,
        "author": {"login": _CLAUDE_BOT},
        "parents": [{"sha": "1" * 40}, {"sha": "9" * 40}],
        "commit": {"message": "Merge branch 'main' into feature"},
    }
    conflict = {
        **merge,
        "sha": "3" * 40,
        "commit": {
            "message": "Merge branch 'main' into feature\n\nConflicts:\n\tbackend/x.py\n\nModel: claude-opus-5-6"
        },
    }
    rows = contributors_from_commits([_valid_row(), conflict])
    assert "claude-opus-5-6" in [c.model for c in rows]


def test_a_hand_resolved_merge_with_an_ordinary_message_keeps_its_author() -> None:
    """#5337: without a merge-tree proof a multi-parent commit is never a pure base merge."""
    merge = {
        "sha": "2" * 40,
        "author": {"login": _GEMINI_BOT},
        "parents": [{"sha": "1" * 40}, {"sha": "9" * 40}],
        "commit": {"message": "Merge branch 'main' into feature"},
    }
    rows = contributors_from_commits([_valid_row(), merge])
    assert (_GEMINI_BOT, "") in [(c.login, c.model) for c in rows]


def test_github_review_marker_on_a_different_commit_yields_no_row() -> None:
    from shared_scripts.independent_exact_head_review import parse_github_reviews

    reviews = [
        {
            "state": "APPROVED",
            "commit_id": "9" * 40,
            "submitted_at": "2026-11-10T08:00:00Z",
            "user": {"login": _CLAUDE_BOT},
            "body": (f"Independent Exact-Head Acceptance Review (`seat` / `claude-opus-5-6`)\nPASS @{_HEAD}"),
        }
    ]
    assert parse_github_reviews(reviews) == []


@pytest.mark.parametrize(("count", "readable"), [(249, True), (250, False)])
def test_commit_history_at_the_endpoint_cap_is_refused(count: int, readable: bool) -> None:
    """GitHub lists at most 250 PR commits, so a list that long may be partial (#5336)."""
    rows = [
        {"sha": f"{i:040x}", "author": {"login": "d-sorgcodexagent[bot]"}, "commit": {"message": "fix"}, "parents": []}
        for i in range(count)
    ]
    if readable:
        assert contributors_from_commits(rows)
    else:
        with pytest.raises(ValueError, match="endpoint cap"):
            contributors_from_commits(rows)
