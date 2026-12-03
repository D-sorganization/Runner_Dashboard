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

from coordination.merge_shepherd_exact_head import collect_review_passes_from_github_reviews
from coordination.merge_shepherd_pass import plan_repo_disarms

from shared_scripts.independent_exact_head_review import (
    independent_review_hold_reason,
    parse_github_reviews,
    parse_issue_comments,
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
