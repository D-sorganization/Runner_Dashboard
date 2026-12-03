"""Authenticated current-head vetoes in the field-list form must block (RM#3152, GM#5994).

Both PRs merged over COMMENTED ``FIX-NEEDED`` reviews filed against their exact head:

- RM#3152 (``caf1a0b8``) was already queued when the vetoes landed; the merge shepherd's
  disarm pass never dequeued it.
- GM#5994 (``c9c48dd4``) was admitted to the queue ~1h after three vetoes at its head.

The vetoes used the field-list body (``- Commit: <sha>`` / ``- Verdict: FIX-NEEDED``)
with no ``FIX-NEEDED @sha`` token, so every parser returned nothing. They were published
by ``d-sorggeneralagent[bot]``, a fleet App the guard did not trust for any verdict.
"""

from __future__ import annotations

import pytest
from coordination.merge_shepherd_exact_head import (
    _commented_review_is_fix_needed,
    collect_review_passes_from_comments,
    collect_review_passes_from_github_reviews,
)
from coordination.merge_shepherd_pass import plan_repo_disarms

from shared_scripts.independent_exact_head_review import (
    independent_review_hold_reason,
    parse_github_reviews,
    parse_issue_comments,
    unresolved_veto_at_head,
)

REPO = "D-sorganization/Gasification_Model"
HEAD = "c9c48dd4d64d02a5f9887c385928c55daec65a9e"  # pragma: allowlist secret (public GM#5994 head SHA)
OLD_HEAD = "b" * 40
AUTHOR_MODEL = "claude-opus-5-5"
GENERAL_BOT = "d-sorggeneralagent[bot]"


def _field_form_body(sha: str = HEAD, verdict: str = "FIX-NEEDED", *, backticks: bool = True) -> str:
    commit = f"`{sha}`" if backticks else sha
    return (
        "## Independent Exact-Head Acceptance Review\n\n"
        f"- Commit: {commit}\n"
        "- Pass: 2\n"
        f"- Verdict: {verdict}\n\n"
        "### Blocking Finding\n"
        "1. Fail-open NaN residual. (Independently confirms the earlier exact-head "
        "`FIX-NEEDED` finding on `c9c48dd4`.)\n"
    )


def _rest_review(body: str, *, login: str = GENERAL_BOT, sha: str = HEAD, state: str = "COMMENTED") -> dict:
    return {
        "state": state,
        "body": body,
        "commit_id": sha,
        "submitted_at": "2026-12-02T17:42:55Z",
        "user": {"login": login},
    }


# --- queue admission: scripts/automerge_guard.py and review-arm read shared_scripts ---


def test_field_form_veto_review_blocks_admission() -> None:
    rows = parse_github_reviews([_rest_review(_field_form_body())])
    assert [(r.verdict, r.head_sha) for r in rows] == [("FIX-NEEDED", HEAD)]
    reasons = independent_review_hold_reason(rows, head_sha=HEAD, author_model=AUTHOR_MODEL)
    assert reasons and "FIX-NEEDED" in reasons[0]


def test_field_form_veto_without_backticks_blocks_admission() -> None:
    rows = parse_github_reviews([_rest_review(_field_form_body(backticks=False))])
    reasons = independent_review_hold_reason(rows, head_sha=HEAD, author_model=AUTHOR_MODEL)
    assert reasons and "FIX-NEEDED" in reasons[0]


def test_field_form_veto_outranks_earlier_approval_at_head() -> None:
    """RM#3152 shape: approvals at 16:55, veto at 17:09 on the same head."""
    approval = {
        "body": f"## Independent Exact-Head Acceptance Review (`seat` / `gemini-4-neon`) — Verdict: `PASS @{HEAD}`",
        "created_at": "2026-12-02T16:56:48Z",
        "user": {"login": "d-sorggeminiagent[bot]"},
    }
    rows = [*parse_issue_comments([approval]), *parse_github_reviews([_rest_review(_field_form_body())])]
    reasons = independent_review_hold_reason(rows, head_sha=HEAD, author_model=AUTHOR_MODEL)
    assert reasons and "FIX-NEEDED" in reasons[0]


def test_field_form_veto_issue_comment_blocks_admission() -> None:
    comment = {"body": _field_form_body(), "created_at": "2026-12-02T17:09:17Z", "user": {"login": GENERAL_BOT}}
    rows = parse_issue_comments([comment])
    reasons = independent_review_hold_reason(rows, head_sha=HEAD, author_model=AUTHOR_MODEL)
    assert reasons and "FIX-NEEDED" in reasons[0]


def test_field_form_veto_at_older_head_does_not_block_new_head() -> None:
    rows = parse_github_reviews([_rest_review(_field_form_body(sha=OLD_HEAD), sha=OLD_HEAD)])
    assert unresolved_at(rows, HEAD) == []


def test_shared_bot_pass_still_never_approves() -> None:
    """The shared fleet bot names no provider, so its PASS stays unattributable (#4323)."""
    rows = parse_github_reviews([_rest_review(_field_form_body(verdict="PASS"))])
    assert rows == []


def test_unauthenticated_login_veto_is_ignored() -> None:
    """A human or external login is not an authenticated fleet publisher."""
    rows = parse_github_reviews([_rest_review(_field_form_body(), login="someone-else")])
    assert rows == []


def unresolved_at(rows: list, head: str) -> list[str]:
    return [r for r in independent_review_hold_reason(rows, head_sha=head, author_model=AUTHOR_MODEL) if "FIX" in r]


# --- already queued: merge-shepherd disarm pass reads GraphQL review nodes ---


def _graphql_review(body: str, *, sha: str = HEAD) -> dict:
    return {
        "state": "COMMENTED",
        "body": body,
        "commit": {"oid": sha},
        "author": {"login": "d-sorggeneralagent"},
        "submittedAt": "2026-12-02T17:09:03Z",
    }


def _queued_node(reviews: list[dict]) -> dict:
    return {
        "number": 5994,
        "title": "pr 5994",
        "isDraft": False,
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "QUEUED",
        "reviewDecision": "APPROVED",
        "author": {"login": "d-sorgclaudeagent"},
        "autoMergeRequest": {},
        "mergeQueueEntry": {"position": 1},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        "labels": {"nodes": []},
        "files": {"pageInfo": {"hasNextPage": False}, "nodes": [{"path": "src/x.py"}]},
        "reviews": {"nodes": reviews},
        "comments": {"nodes": []},
    }


def test_shepherd_binds_field_form_review_as_rejection() -> None:
    passes = collect_review_passes_from_github_reviews([_graphql_review(_field_form_body())], 5994)
    assert [(p.verdict, p.head_sha) for p in passes] == [("reject", HEAD)]


def test_shepherd_dequeues_queued_pr_with_field_form_veto() -> None:
    approval = {
        "state": "APPROVED",
        "commit": {"oid": HEAD},
        "author": {"login": "d-sorggeminiagent"},
        "submittedAt": "2026-12-02T16:55:54Z",
    }
    node = _queued_node([approval, _graphql_review(_field_form_body())])
    disarms = plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=(), live=False)
    assert [(a.pr_number, a.kind) for a in disarms] == [(5994, "disarm")]


def test_shepherd_ignores_field_form_veto_citing_other_commit() -> None:
    """The body names the commit it judged; a review filed on HEAD citing another SHA binds nothing."""
    body = _field_form_body(sha=OLD_HEAD)
    passes = collect_review_passes_from_github_reviews([_graphql_review(body, sha=HEAD)], 5994)
    assert passes == ()


def test_shepherd_field_form_pass_is_not_a_rejection() -> None:
    passes = collect_review_passes_from_github_reviews([_graphql_review(_field_form_body(verdict="PASS"))], 5994)
    assert passes == ()


# --- #4887 exact-head review: incidental inline mentions must not override the field form ---


def _field_form_with_history(verdict: str = "FIX-NEEDED") -> str:
    """A current-head field-form veto whose prose cites an earlier inline approval/retraction."""
    return (
        _field_form_body(verdict=verdict)
        + "\nThe earlier review was\nPASS @"
        + OLD_HEAD
        + "\nand a later note read\nWITHDRAWN @"
        + OLD_HEAD
        + "\n"
    )


_GEMINI_PASS_AT_HEAD = {
    "body": f"## Independent Exact-Head Acceptance Review (`seat` / `gemini-4-neon`) — Verdict: `PASS @{HEAD}`",
    "created_at": "2026-12-02T16:56:48Z",
    "user": {"login": "d-sorggeminiagent[bot]"},
}


@pytest.mark.parametrize("publisher", [GENERAL_BOT, "d-sorgcodexagent[bot]"])
@pytest.mark.parametrize("verdict", ["FIX-NEEDED", "BLOCKED"])
def test_historical_inline_mention_cannot_hide_a_current_field_form_veto_in_a_comment(
    publisher: str, verdict: str
) -> None:
    comment = {
        "body": _field_form_with_history(verdict),
        "created_at": "2026-12-02T17:09:17Z",
        "user": {"login": publisher},
    }
    rows = [*parse_issue_comments([_GEMINI_PASS_AT_HEAD]), *parse_issue_comments([comment])]
    assert (verdict, HEAD) in [(r.verdict, r.head_sha) for r in rows]
    reasons = independent_review_hold_reason(rows, head_sha=HEAD, author_model=AUTHOR_MODEL)
    assert reasons and verdict in reasons[0]


@pytest.mark.parametrize("publisher", [GENERAL_BOT, "d-sorgcodexagent[bot]"])
def test_historical_inline_mention_cannot_hide_a_current_field_form_veto_in_a_review(publisher: str) -> None:
    rows = [
        *parse_issue_comments([_GEMINI_PASS_AT_HEAD]),
        *parse_github_reviews([_rest_review(_field_form_with_history(), login=publisher)]),
    ]
    reasons = independent_review_hold_reason(rows, head_sha=HEAD, author_model=AUTHOR_MODEL)
    assert reasons and "FIX-NEEDED" in reasons[0]


def test_shepherd_review_veto_survives_a_historical_inline_mention() -> None:
    body = _field_form_body() + f"\nFIX-NEEDED @{OLD_HEAD} was the earlier pass.\n"
    passes = collect_review_passes_from_github_reviews([_graphql_review(body)], 5994)
    assert [(p.verdict, p.head_sha) for p in passes] == [("reject", HEAD)]


# --- #4887 exact-head review: an issue-comment field-form veto must dequeue a queued PR ---


def _graphql_comment(body: str, *, login: str = "d-sorggeneralagent") -> dict:
    return {"body": body, "author": {"login": login}, "createdAt": "2026-12-02T17:09:17Z"}


@pytest.mark.parametrize("verdict", ["FIX-NEEDED", "BLOCKED"])
def test_shepherd_binds_field_form_comment_as_rejection(verdict: str) -> None:
    comments = [_graphql_comment(_field_form_with_history(verdict))]
    passes = collect_review_passes_from_comments(comments, 5994, author_login="d-sorgclaudeagent")
    assert [(p.verdict, p.head_sha) for p in passes] == [("reject", HEAD)]


@pytest.mark.parametrize("verdict", ["FIX-NEEDED", "BLOCKED"])
def test_shepherd_dequeues_queued_pr_with_field_form_comment_veto(verdict: str) -> None:
    node = _queued_node([])
    node["comments"] = {"nodes": [_graphql_comment(_field_form_body(verdict=verdict))]}
    disarms = plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=(), live=False)
    assert [(a.pr_number, a.kind) for a in disarms] == [(5994, "disarm")]


def test_shepherd_field_form_comment_citing_other_commit_does_not_dequeue() -> None:
    node = _queued_node([])
    node["comments"] = {"nodes": [_graphql_comment(_field_form_body(sha=OLD_HEAD))]}
    assert plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=(), live=False) == []


def test_shepherd_field_form_comment_from_unauthenticated_login_does_not_dequeue() -> None:
    node = _queued_node([])
    node["comments"] = {"nodes": [_graphql_comment(_field_form_body(), login="someone-else")]}
    assert plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=(), live=False) == []


def _marker(verdict: str, sha: str, model: str = "") -> str:
    heading = "## Independent Exact-Head Acceptance Review"
    if model:
        heading += f" (`seat` / `{model}`)"
    return f"{heading}\n\n{verdict} @{sha}\n"


def _comment(body: str, login: str = "d-sorgcodexagent[bot]") -> dict[str, object]:
    return {"body": body, "created_at": "2026-12-03T07:42:35Z", "user": {"login": login}}


@pytest.mark.parametrize("fence", [True, False])
def test_quoted_field_list_cannot_repin_a_veto_onto_the_live_head(fence: bool) -> None:
    old = f"- Commit: `{OLD_HEAD}`\n- Verdict: FIX-NEEDED\n"
    quoted = f"```\n{old}```\n" if fence else "\n".join(f"> {line}" for line in old.splitlines()) + "\n"
    body = (
        "## Independent Exact-Head Acceptance Review (`seat` / `claude-opus-4-1`)\n\n"
        f"- Commit: `{HEAD}`\n- Pass: 1\n- Verdict: PASS\n\n{quoted}"
    )
    rows = parse_issue_comments([_comment(body)])
    assert [r for r in rows if r.head_sha == HEAD and r.verdict in {"FIX-NEEDED", "BLOCKED"}] == []
    if fence:
        node = _queued_node([])
        node["comments"] = {"nodes": [_graphql_comment(body, login="d-sorgcodexagent")]}
        assert plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=(), live=False) == []


def test_separate_field_lists_do_not_share_a_commit() -> None:
    body = (
        "## Independent Exact-Head Acceptance Review (`seat` / `claude-opus-4-1`)\n\n"
        f"- Commit: `{HEAD}`\n- Verdict: PASS\n\n- Commit: `{OLD_HEAD}`\n- Verdict: FIX-NEEDED\n"
    )
    rows = parse_issue_comments([_comment(body)])
    assert [(r.verdict, r.head_sha) for r in rows] == [("FIX-NEEDED", OLD_HEAD)]
    passes = collect_review_passes_from_comments(
        [_graphql_comment(body, login="d-sorgcodexagent")], 5994, author_login="d-sorgclaudeagent"
    )
    assert [(p.verdict, p.head_sha) for p in passes] == [("reject", OLD_HEAD)]


def test_veto_only_publisher_can_withdraw_its_own_veto() -> None:
    cases = (
        (_marker("FIX-NEEDED", HEAD, "qwen3.8-flash"), _marker("WITHDRAWN", HEAD, "qwen3.8-flash")),
        (_field_form_body(), _marker("WITHDRAWN", HEAD)),
    )
    for veto, withdrawn in cases:
        rows = parse_issue_comments(
            [
                {"body": veto, "created_at": "2026-12-02T17:09:17Z", "user": {"login": GENERAL_BOT}},
                {"body": withdrawn, "created_at": "2026-12-02T18:09:17Z", "user": {"login": GENERAL_BOT}},
            ]
        )
        assert unresolved_veto_at_head(rows, head_sha=HEAD, author_model=AUTHOR_MODEL) is None
    node = _queued_node([])
    later = _graphql_comment(_marker("WITHDRAWN", HEAD), login="d-sorggeneralagent")
    later["createdAt"] = "2026-12-02T18:09:17Z"
    node["comments"] = {"nodes": [_graphql_comment(_field_form_body()), later]}
    assert plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=(), live=False) == []


# --- #4897 exact-head review: field order, metadata keys, and the hub relay ---

HUB_GRAPHQL = "d-sorg-runner-dashboard"
HUB_REST = "d-sorg-runner-dashboard[bot]"


def _verdict_before_commit(sha: str = HEAD, verdict: str = "FIX-NEEDED") -> str:
    """Blocking verdict listed before Commit, with only a single-word metadata field between them."""
    return (
        "## Independent Exact-Head Acceptance Review (gemini / `gemini-4-neon-high`)\n\n"
        f"- Verdict: {verdict}\n"
        "- Pass: 1\n"
        f"- Commit: `{sha}`\n"
    )


def _metadata_between_fields(sha: str = HEAD, verdict: str = "FIX-NEEDED") -> str:
    """Commit before Verdict, split by spaced, hyphenated, and underscored metadata keys."""
    return (
        "## Independent Exact-Head Acceptance Review (gemini / `gemini-4-neon-high`)\n\n"
        f"- Commit: `{sha}`\n"
        "- Reviewer model: gemini-4-neon-high\n"
        "- Base branch: main\n"
        "- Review-Pass: 2\n"
        "- reviewer_model: gemini-4-neon-high\n"
        f"- Verdict: {verdict}\n"
    )


def _hub_relay_field_form(sha: str = HEAD, pr: int = 5994) -> str:
    """Hub-relayed field-form veto that also carries the inline and STAFF_RESULT lines."""
    return (
        "## Independent Exact-Head Acceptance Review (gemini / `gemini-4-neon-high`)\n\n"
        f"- Commit: `{sha}`\n"
        "- Verdict: FIX-NEEDED\n"
        f"FIX-NEEDED @{sha}\n"
        f"STAFF_RESULT: review changes #{pr} @{sha}\n"
    )


@pytest.mark.parametrize("body_for", [_verdict_before_commit, _metadata_between_fields])
@pytest.mark.parametrize("verdict", ["FIX-NEEDED", "BLOCKED"])
def test_field_list_order_and_metadata_still_block_admission(body_for, verdict: str) -> None:
    body = body_for(verdict=verdict)
    rows = parse_github_reviews([_rest_review(body)])
    assert [(r.verdict, r.head_sha) for r in rows] == [(verdict, HEAD)]
    reasons = independent_review_hold_reason(rows, head_sha=HEAD, author_model=AUTHOR_MODEL)
    assert reasons and verdict in reasons[0]


@pytest.mark.parametrize("body_for", [_verdict_before_commit, _metadata_between_fields])
def test_field_list_order_and_metadata_dequeue_on_both_shepherd_surfaces(body_for) -> None:
    body = body_for()
    assert _commented_review_is_fix_needed(body, HEAD) is True
    passes = collect_review_passes_from_comments([_graphql_comment(body)], 5994, author_login="d-sorgclaudeagent")
    assert [(p.verdict, p.head_sha) for p in passes] == [("reject", HEAD)]
    review_passes = collect_review_passes_from_github_reviews([_graphql_review(body)], 5994)
    assert [(p.verdict, p.head_sha) for p in review_passes] == [("reject", HEAD)]


@pytest.mark.parametrize("login", [HUB_GRAPHQL, HUB_REST])
def test_hub_relay_field_form_comment_dequeues(login: str) -> None:
    """The hub App names no provider, but admission trusts it, so its veto must dequeue too."""
    body = _hub_relay_field_form()
    comment = {"body": body, "created_at": "2026-12-03T18:15:42Z", "user": {"login": HUB_REST}}
    admitted = parse_issue_comments([comment])
    assert [(r.verdict, r.head_sha) for r in admitted] == [("FIX-NEEDED", HEAD)]
    passes = collect_review_passes_from_comments(
        [_graphql_comment(body, login=login)], 5994, author_login="d-sorgclaudeagent"
    )
    assert [(p.verdict, p.head_sha) for p in passes] == [("reject", HEAD)]
    node = _queued_node([])
    node["comments"] = {"nodes": [_graphql_comment(body, login=login)]}
    disarms = plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=(), live=False)
    assert [(a.pr_number, a.kind) for a in disarms] == [(5994, "disarm")]


def test_reordered_field_list_from_unauthenticated_login_still_ignored() -> None:
    rows = parse_github_reviews([_rest_review(_verdict_before_commit(), login="someone-else")])
    assert rows == []
