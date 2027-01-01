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
    _identity_families,
    _model_family,
    collect_review_passes_from_comments,
    collect_review_passes_from_github_reviews,
)

HEAD = "a" * 40
GENERAL = "d-sorggeneralagent[bot]"
CODEX = "d-sorgcodexagent[bot]"
CLAUDE = "d-sorgclaudeagent[bot]"
CURSOR = "d-sorgcursoragent[bot]"
HUB_RELAY = "d-sorg-runner-dashboard[bot]"
EXTERNAL = "random-external-user"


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
CLAUDE_LOGIN_COMMIT = ({"login": CLAUDE, "model": "anthropic/claude-sonnet-4"},)
UNATTRIBUTABLE_COMMIT = ({"login": GENERAL, "model": ""},)


@pytest.mark.unit
def test_muse_family_is_muse_not_meta() -> None:
    # #5644 vocabulary: muse-* is its own family, distinct from meta (llama-*),
    # so a muse contributor must not block, or be blocked by, a meta reviewer.
    assert _model_family("muse-ember-1.1") == "muse"
    assert _identity_families(GENERAL, "muse/muse-ember-1.1") == frozenset({"muse"})
    assert _identity_families(GENERAL, "meta/llama-3") == frozenset({"meta"})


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
                        # The real GitActor shape the snapshot query requests.
                        "author": {"user": {"login": GENERAL}},
                    }
                }
            ],
        }
    }
    assert pr_contributors_from_node(node) == ({"login": GENERAL, "model": "anthropic/claude-sonnet-4"},)
    # Absent commits data -> legacy fallback (None).
    assert pr_contributors_from_node({}) is None
    assert pr_contributors_from_node({"commits": {"nodes": []}}) is None
    # Commit rows carrying none of the selected attribution fields are absent
    # data (legacy fixtures), not present-but-empty attribution.
    assert pr_contributors_from_node({"commits": {"nodes": [{"commit": {"oid": HEAD}}]}}) is None
    # Truncated history cannot prove the contributor set -> fail closed.
    truncated = {"commits": {"pageInfo": {"hasPreviousPage": True}, "nodes": []}}
    assert pr_contributors_from_node(truncated) == ()


@pytest.mark.unit
def test_snapshot_query_selects_valid_git_actor_user_login() -> None:
    from coordination.merge_shepherd_pass import OPEN_PRS_PAGE_QUERY, OPEN_PRS_QUERY

    for query in (OPEN_PRS_QUERY, OPEN_PRS_PAGE_QUERY):
        assert "author { user { login } }" in query
        commits = query.split("commits(last:")[1].split("timelineItems")[0]
        assert "author { login }" not in commits


@pytest.mark.unit
def test_present_but_unattributable_commit_fails_closed() -> None:
    from coordination.merge_shepherd_pass import pr_contributors_from_node

    node = {"commits": {"nodes": [{"commit": {"oid": HEAD, "messageHeadline": "fix: x", "messageBody": ""}}]}}
    contributors = pr_contributors_from_node(node)
    assert contributors == ({"login": "", "model": ""},)
    rows = collect_review_passes_from_comments(
        [_staff_comment(CLAUDE)], 5657, author_login=CODEX, contributors=contributors
    )
    assert rows == ()


@pytest.mark.unit
def test_conflicting_login_and_model_families_both_block() -> None:
    # Case B: codex login with a claude trailer contributes BOTH families.
    rows = collect_review_passes_from_comments(
        [_staff_comment(CLAUDE)],
        5657,
        author_login=GENERAL,
        contributors=({"login": CODEX, "model": "claude-opus-5-6"},),
    )
    assert rows == ()


@pytest.mark.unit
def test_second_model_trailer_blocks() -> None:
    from coordination.merge_shepherd_pass import pr_contributors_from_node

    node = {
        "commits": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {
                    "commit": {
                        "oid": HEAD,
                        "messageBody": "Model: muse-spark\n\nModel: claude-sonnet-4",
                        "author": {"user": {"login": GENERAL}},
                    }
                }
            ],
        }
    }
    contributors = pr_contributors_from_node(node)
    assert contributors is not None
    assert {c["model"] for c in contributors} == {"muse-spark", "claude-sonnet-4"}
    rows = collect_review_passes_from_comments(
        [_staff_comment(CLAUDE)], 5657, author_login=GENERAL, contributors=contributors
    )
    assert rows == ()


@pytest.mark.unit
def test_co_author_trailer_blocks() -> None:
    from coordination.merge_shepherd_pass import pr_contributors_from_node

    node = {
        "commits": {
            "pageInfo": {"hasPreviousPage": False},
            "nodes": [
                {
                    "commit": {
                        "oid": HEAD,
                        "messageBody": "Model: muse-spark\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
                        "author": {"user": {"login": GENERAL}},
                    }
                }
            ],
        }
    }
    contributors = pr_contributors_from_node(node)
    rows = collect_review_passes_from_comments(
        [_staff_comment(CLAUDE)], 5657, author_login=GENERAL, contributors=contributors
    )
    assert rows == ()
    # A genuinely independent reviewer still counts on the same commits.
    rows = collect_review_passes_from_comments(
        [_staff_comment(CODEX)], 5657, author_login=GENERAL, contributors=contributors
    )
    assert [r.verdict for r in rows] == ["approve"]


@pytest.mark.unit
def test_unmapped_model_on_shared_login_fails_closed() -> None:
    rows = collect_review_passes_from_comments(
        [_staff_comment(CODEX)], 5657, author_login=GENERAL, contributors=({"login": GENERAL, "model": "mystery-x"},)
    )
    assert rows == ()


@pytest.mark.unit
def test_github_review_body_declared_model_blocks() -> None:
    body = (
        f"## Independent Exact-Head Acceptance Review (lane / `gpt-5-codex`)\n"
        f"Verdict: PASS @{HEAD}\n\nModel: claude-opus-5-6"
    )
    review = {
        "state": "APPROVED",
        "body": body,
        "submittedAt": "2026-12-02T00:00:00Z",
        "author": {"login": CODEX},
        "commit": {"oid": HEAD},
    }
    rows = collect_review_passes_from_github_reviews([review], 5657, author_login=GENERAL, contributors=CLAUDE_COMMIT)
    assert rows == ()


def _marker_comment(login: str, model: str = "gpt-5-codex") -> dict:
    return {
        "body": f"## Independent Exact-Head Acceptance Review (lane / `{model}`)\nVerdict: PASS @{HEAD}",
        "author": {"login": login},
        "createdAt": "2026-12-02T00:00:00Z",
    }


@pytest.mark.unit
@pytest.mark.parametrize("login", [EXTERNAL, GENERAL])
def test_untrusted_login_never_counts_on_comment_surface(login: str) -> None:
    # #5659 review: a self-declared model in the body cannot authenticate an
    # external account, and the veto-only general App may never approve.
    rows = collect_review_passes_from_comments(
        [_marker_comment(login)], 5657, author_login=GENERAL, contributors=CLAUDE_LOGIN_COMMIT
    )
    assert rows == ()


@pytest.mark.unit
@pytest.mark.parametrize("login", [EXTERNAL, GENERAL])
def test_untrusted_login_never_counts_on_github_review_surface(login: str) -> None:
    rows = collect_review_passes_from_github_reviews(
        [_explicit_pass_review(login)], 5657, author_login=GENERAL, contributors=CLAUDE_LOGIN_COMMIT
    )
    assert rows == ()


@pytest.mark.unit
def test_hub_relay_marker_comment_still_counts_with_declared_model() -> None:
    rows = collect_review_passes_from_comments(
        [_marker_comment(HUB_RELAY)], 5657, author_login=GENERAL, contributors=CLAUDE_COMMIT
    )
    assert [r.verdict for r in rows] == ["approve"]
    # The relay without a declared model names no family and fails closed.
    rows = collect_review_passes_from_comments(
        [_staff_comment(HUB_RELAY)], 5657, author_login=GENERAL, contributors=CLAUDE_COMMIT
    )
    assert rows == ()


@pytest.mark.unit
def test_router_contributor_without_model_fails_closed() -> None:
    # #5100/#5657: a multi-vendor router login names no vendor family, so an
    # empty Model: trailer cannot prove independence from any reviewer.
    contributors = ({"login": CURSOR, "model": ""},)
    rows = collect_review_passes_from_comments(
        [_staff_comment(CLAUDE)], 5657, author_login=GENERAL, contributors=contributors
    )
    assert rows == ()
    rows = collect_review_passes_from_github_reviews(
        [_explicit_pass_review(CLAUDE)], 5657, author_login=GENERAL, contributors=contributors
    )
    assert rows == ()


@pytest.mark.unit
def test_store_pass_from_contributor_family_filtered_in_planner() -> None:
    from coordination.merge_shepherd_exact_head import HeadReviewPass, filter_independent_store_passes

    store_row = HeadReviewPass(
        pr=5657,
        head_sha=HEAD,
        verdict="approve",
        recorded_at="2026-12-02T00:00:00Z",
        reviewer_model="claude-sonnet-4",
        reviewer_provider="claude",
    )
    kept = HeadReviewPass(
        pr=5657,
        head_sha=HEAD,
        verdict="approve",
        recorded_at="2026-12-02T00:00:00Z",
        reviewer_model="gpt-5",
        reviewer_provider="codex",
    )
    assert filter_independent_store_passes((store_row, kept), author_login=GENERAL, contributors=CLAUDE_COMMIT) == (
        kept,
    )
    # Legacy rule (no contributors) leaves store rows untouched.
    assert filter_independent_store_passes((store_row,), author_login=GENERAL, contributors=None) == (store_row,)
