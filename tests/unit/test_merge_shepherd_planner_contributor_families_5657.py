"""#5657: planner PASS independence must judge commit contributor families.

The planner previously compared only the reviewer's login family to the PR
opener's login family, so (a) a Claude-authored commit on a PR opened by a
different login could be approved by a Claude reviewer, and (b) a PR opened
by the shared general App (family ``fleet``) could never receive a counted
PASS. Contributors supplied by the caller are judged instead; an
unattributable contributor fails closed.
"""

from __future__ import annotations

import pytest
from coordination.merge_shepherd_exact_head import (
    collect_review_passes_from_comments,
    collect_review_passes_from_github_reviews,
)

HEAD = "a" * 40
GENERAL = "d-sorggeneralagent[bot]"
CODEX = "d-sorgcodexagent[bot]"
CLAUDE = "d-sorgclaudeagent[bot]"


def _staff_comment(login: str) -> dict:
    return {
        "body": f"STAFF_RESULT: review approve #5657 @{HEAD}",
        "author": {"login": login},
        "createdAt": "2026-12-02T00:00:00Z",
    }


def _explicit_pass_review(login: str) -> dict:
    body = f"## Independent Exact-Head Acceptance Review (lane / `gpt-5-codex`)\nVerdict: PASS @{HEAD}"
    return {
        "state": "APPROVED",
        "body": body,
        "submittedAt": "2026-12-02T00:00:00Z",
        "author": {"login": login},
        "commit": {"oid": HEAD},
    }


CLAUDE_COMMIT = ({"login": GENERAL, "model": "anthropic/claude-sonnet-4"},)
UNATTRIBUTABLE_COMMIT = ({"login": GENERAL, "model": ""},)


@pytest.mark.unit
def test_general_app_pr_with_claude_commits_accepts_codex_pass() -> None:
    rows = collect_review_passes_from_comments(
        [_staff_comment(CODEX)], 5657, author_login=GENERAL, contributors=CLAUDE_COMMIT
    )
    assert [r.verdict for r in rows] == ["approve"]


@pytest.mark.unit
def test_claude_commit_blocks_claude_reviewer_despite_different_opener() -> None:
    rows = collect_review_passes_from_comments(
        [_staff_comment(CLAUDE)], 5657, author_login=CODEX, contributors=CLAUDE_COMMIT
    )
    assert rows == ()


@pytest.mark.unit
def test_unattributable_commit_fails_closed_for_general_app_pr() -> None:
    rows = collect_review_passes_from_comments(
        [_staff_comment(CODEX)], 5657, author_login=GENERAL, contributors=UNATTRIBUTABLE_COMMIT
    )
    assert rows == ()


@pytest.mark.unit
def test_empty_contributors_fail_closed() -> None:
    rows = collect_review_passes_from_comments([_staff_comment(CODEX)], 5657, author_login=GENERAL, contributors=())
    assert rows == ()


@pytest.mark.unit
def test_github_reviews_use_contributor_families() -> None:
    rows = collect_review_passes_from_github_reviews(
        [_explicit_pass_review(CODEX)], 5657, author_login=GENERAL, contributors=CLAUDE_COMMIT
    )
    assert [r.verdict for r in rows] == ["approve"]
    blocked = collect_review_passes_from_github_reviews(
        [_explicit_pass_review(CODEX)], 5657, author_login=GENERAL, contributors=({"login": CODEX, "model": "gpt-5"},)
    )
    assert blocked == ()


@pytest.mark.unit
def test_legacy_login_rule_when_no_contributors_supplied() -> None:
    # No contributors argument: the pre-#5657 opener-login rule is unchanged.
    assert collect_review_passes_from_comments([_staff_comment(CODEX)], 5657, author_login=GENERAL) == ()
    rows = collect_review_passes_from_comments([_staff_comment(CLAUDE)], 5657, author_login=CODEX)
    assert [r.verdict for r in rows] == ["approve"]


@pytest.mark.unit
def test_marker_model_reviewer_matched_against_contributor() -> None:
    body = f"## Independent Exact-Head Acceptance Review (lane / `claude-sonnet-4`)\nVerdict: PASS @{HEAD}"
    comment = {"body": body, "author": {"login": GENERAL}, "createdAt": "2026-12-02T00:00:00Z"}
    rows = collect_review_passes_from_comments([comment], 5657, author_login=CODEX, contributors=CLAUDE_COMMIT)
    assert rows == ()


@pytest.mark.unit
@pytest.mark.parametrize("bad_pr", [True, 0, -1, 1.5, float("nan")])
def test_collect_rejects_invalid_pr(bad_pr: object) -> None:
    with pytest.raises(ValueError):
        collect_review_passes_from_comments([_staff_comment(CODEX)], bad_pr, author_login=CODEX)  # type: ignore[arg-type]


@pytest.mark.unit
def test_malformed_contributor_fails_closed_not_crashes() -> None:
    rows = collect_review_passes_from_comments(
        [_staff_comment(CODEX)],
        5657,
        author_login=GENERAL,
        contributors=({"login": 42, "model": None},),  # type: ignore[dict-item]
    )
    assert rows == ()


@pytest.mark.unit
def test_planner_extracts_contributors_from_graphql_node() -> None:
    from coordination.merge_shepherd_pass import pr_contributors_from_node

    node = {
        "commits": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {
                    "commit": {
                        "oid": HEAD,
                        "messageHeadline": "fix: thing",
                        "messageBody": "Model: anthropic/claude-sonnet-4",
                        "authors": {"nodes": [{"login": GENERAL}]},
                    }
                }
            ],
        }
    }
    assert pr_contributors_from_node(node) == ({"login": GENERAL, "model": "anthropic/claude-sonnet-4"},)
    # No attribution fields at all -> legacy fallback (None).
    assert pr_contributors_from_node({"commits": {"nodes": [{"commit": {"oid": HEAD}}]}}) is None
    # Truncated history cannot prove the contributor set -> fail closed.
    truncated = {"commits": {"pageInfo": {"hasPreviousPage": True}, "nodes": []}}
    assert pr_contributors_from_node(truncated) == ()
