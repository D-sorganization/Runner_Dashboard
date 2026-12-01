"""#4802: exact-head verdict tokens bind with optional whitespace before ``@<sha>``.

Replays the UD#16080 shape (``PASS @346ddf12...``, single space) and the UD#16104
shape (``FIX-NEEDED@3f429ab7b612...``, no space) through the merge-shepherd parser
and pins the shared_scripts parser contract, while the strict independence rules
(marker phrase, exact-head SHA, provider independence, quoted-mention exclusion)
must keep rejecting everything they rejected before.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from coordination.merge_shepherd_exact_head import (
    collect_review_passes_from_comments,
    collect_review_passes_from_github_reviews,
    pass_at_head,
)

from shared_scripts.independent_exact_head_review import parse_independent_review_comment

# Replay targets from the 2026-11-30 window (Runner_Dashboard#4802).
HEAD_16080 = "346ddf1269b833cb8a588b5bcaf4c43857f4a630"  # pragma: allowlist secret
HEAD_16104 = "3f429ab7b612" + "0123456789abcdef0123456789ab"  # pragma: allowlist secret
MARKER = "Independent Exact-Head Acceptance Review"
CLAUDE = "d-sorgclaudeagent[bot]"
GEMINI = "d-sorggeminiagent[bot]"
NOW = datetime(2026, 11, 30, 17, tzinfo=UTC)


def _marker_comment(sha: str, gap: str, verdict: str = "PASS") -> dict[str, object]:
    body = (
        f"## {MARKER} (desk-review / `claude-sonnet-4-6`)\n\n"
        f"Required checks green; contract holds at the reviewed head.\n\n"
        f"{verdict}{gap}@{sha}\n"
    )
    return {
        "body": body,
        "author": {"login": CLAUDE},
        "createdAt": "2026-11-30T16:33:08Z",
    }


def test_replay_ud16080_spaced_pass_binds_exact_head() -> None:
    rows = collect_review_passes_from_comments([_marker_comment(HEAD_16080, " ")], 16080, author_login=GEMINI)
    assert [(row.verdict, row.head_sha) for row in rows] == [("approve", HEAD_16080)]
    assert pass_at_head(rows, pr=16080, head_sha=HEAD_16080, now=NOW) == (True, "exact_head_pass")


def test_replay_ud16104_unspaced_fix_needed_comment_binds_veto() -> None:
    veto = _marker_comment(HEAD_16104, "", "FIX-NEEDED")
    rows = list(collect_review_passes_from_comments([veto], 16104, author_login=GEMINI))
    assert [(row.verdict, row.head_sha) for row in rows] == [("reject", HEAD_16104)]
    # A later same-head PASS cannot erase the objection (arrival-order veto, #4778).
    rows.append(collect_review_passes_from_comments([_marker_comment(HEAD_16104, " ")], 16104, author_login=GEMINI)[0])
    ok, detail = pass_at_head(rows, pr=16104, head_sha=HEAD_16104, now=NOW)
    assert (ok, detail) == (False, "rejected_at_head")


def test_replay_ud16104_unspaced_fix_needed_in_commented_review_binds_veto() -> None:
    review = {
        "state": "COMMENTED",
        "body": (
            f"### {MARKER} (desk-review / `claude-sonnet-4-6`) — {HEAD_16104[:7]} holds:\n\nFIX-NEEDED@{HEAD_16104}"
        ),
        "commit": {"oid": HEAD_16104},
        "author": {"login": CLAUDE},
        "submittedAt": "2026-11-30T16:40:00Z",
    }
    rows = collect_review_passes_from_github_reviews([review], 16104, author_login=GEMINI)
    assert [(row.verdict, row.head_sha) for row in rows] == [("reject", HEAD_16104)]


def test_unspaced_pass_comment_binds_exact_head() -> None:
    rows = collect_review_passes_from_comments([_marker_comment(HEAD_16080, "")], 16080, author_login=GEMINI)
    assert [(row.verdict, row.head_sha) for row in rows] == [("approve", HEAD_16080)]


def test_quoted_unspaced_pass_mention_does_not_bind() -> None:
    body = (
        f"### {MARKER} (desk-review / `claude-sonnet-4-6`)\n\n"
        f"The previous round pasted `PASS@{HEAD_16080}` here; that verdict was retracted.\n"
    )
    rows = collect_review_passes_from_comments(
        [{"body": body, "author": {"login": CLAUDE}, "createdAt": "2026-11-30T16:33:08Z"}],
        16080,
        author_login=GEMINI,
    )
    assert rows == ()


def test_self_authored_pass_still_rejected_regardless_of_spacing() -> None:
    for gap in ("", " "):
        rows = collect_review_passes_from_comments([_marker_comment(HEAD_16080, gap)], 16080, author_login=CLAUDE)
        assert rows == ()


def test_token_without_marker_still_rejected_regardless_of_spacing() -> None:
    for gap in ("", " "):
        comment = {
            "body": f"LGTM, PASS{gap}@{HEAD_16080}",
            "author": {"login": CLAUDE},
            "createdAt": "2026-11-30T16:33:08Z",
        }
        rows = collect_review_passes_from_comments([comment], 16080, author_login=GEMINI)
        assert rows == ()


@pytest.mark.parametrize("gap", ["", " ", "  ", "\t"])
@pytest.mark.parametrize("verdict", ["PASS", "FIX-NEEDED", "BLOCKED"])
def test_shared_parser_accepts_optional_whitespace(verdict: str, gap: str) -> None:
    body = f"### {MARKER} (`seat` / `claude-sonnet-4-6`) — {verdict}{gap}@{HEAD_16080}"
    row = parse_independent_review_comment(body)
    assert row is not None
    assert (row.verdict, row.head_sha) == (verdict, HEAD_16080)
