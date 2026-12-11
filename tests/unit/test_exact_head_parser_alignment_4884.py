"""#4884: the Signal 5 parser and the merge shepherd must not contradict on live shapes.

Replays three receipts from policy revision ``8c13ebe2``:

- ``D-sorganization/AffineDrift#5933`` at ``035b2469`` — the shepherd recorded
  ``detail=exact_head_verdict+exact_head_pass`` while ``automerge_guard`` emitted
  ``merge_hold:no independent exact-head verdict at current head``. Three independent
  GitHub ``APPROVED`` reviews existed at the head, and the Gemini issue comment
  (7352870399) published a spaced display-name model, ``(Antigravity WSL / Gemini 4
  Neon High)``, that ``_REVIEWER_MODEL`` cannot capture, yielding ``reviewer_model=""``.
- ``D-sorganization/UpstreamDrift#16154`` at ``cefc3cd5`` — the eligible control: plain
  hyphenated tokens (``grok-4.7-high``, ``gemini``, ``qwen3.8-flash``) already clear.
- ``D-sorganization/Runner_Dashboard#4805`` at ``bbe2c18a`` — the blocking control: the
  hub relay comment 7290915181 carried ``STAFF_RESULT: review changes #4805 @bbe2c18``;
  the shepherd recorded ``rejected_at_head`` while both Signal 5 copies saw no veto and
  the later Claude PASS (7291414666) cleared the gate.
"""

from __future__ import annotations

import runpy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared_scripts import independent_exact_head_review

pytestmark = pytest.mark.unit

MARKER = independent_exact_head_review.INDEPENDENT_REVIEW_MARKER

CLAUDE_BOT = "d-sorgclaudeagent[bot]"
CODEX_BOT = "d-sorgcodexagent[bot]"
GEMINI_BOT = "d-sorggeminiagent[bot]"
HUB_BOT = "d-sorg-runner-dashboard[bot]"

AD_HEAD = "035b246950405c42881304d4a394fc2915b19924"  # pragma: allowlist secret
UD_HEAD = "cefc3cd5a91c8d307c7ec8cbfff3f3791b7ca5a3"  # pragma: allowlist secret
RD_HEAD = "bbe2c18a86b51121a9ca894cca913b93e101aba3"  # pragma: allowlist secret
# The receipts below are frozen at 2026-12-02. The shepherd's exact-head TTL is measured
# against ``now``, so every backend call evaluates at this receipt-time clock rather than
# the wall clock, which would expire the 72h pass and fail the replay (#4901).
_NOW = datetime(2026, 12, 2, 19, 0, tzinfo=UTC)


@pytest.fixture(params=["shared", "synced"])
def reader(request: pytest.FixtureRequest) -> SimpleNamespace:
    if request.param == "shared":
        return SimpleNamespace(**vars(independent_exact_head_review))
    path = Path(__file__).resolve().parents[2] / "vendor/rm-sync-4315/shared_scripts/independent_exact_head_review.py"
    return SimpleNamespace(**runpy.run_path(str(path)))


def explicit_pass_body(sha: str, model: str = "claude-sonnet-4-6") -> str:
    """The canonical marker body of an independent exact-head PASS at ``sha`` (#4885).

    A GitHub ``APPROVED`` state alone is not an exact-head verdict for the merge shepherd
    or ``automerge_guard``; fixtures that model an approval carry this body.
    """
    return f"## {MARKER} (desk-review / `{model}`)\n\nVERDICT: PASS@{sha}\n"


def _comment(login: str, body: str, at: str) -> dict[str, object]:
    return {"body": body, "created_at": at, "user": {"login": login}}


# AD#5933 issue comment 7352870399 (truncated prose, verbatim marker and verdict lines).
AD_SPACED_MODEL_COMMENT = _comment(
    GEMINI_BOT,
    f"## {MARKER} (Antigravity WSL / Gemini 4 Neon High)\n\n"
    f"- **Head:** `{AD_HEAD}`\n"
    f"- **Verdict:** PASS@{AD_HEAD}\n\n"
    "### Verification Summary\n- verifier-skip fix confirmed at the pinned head.\n",
    "2026-12-02T17:04:47Z",
)
# AD#5933 review 6155502902: APPROVED, marker body without a (seat / model) parenthetical.
AD_APPROVED_MARKER_REVIEW = {
    "state": "APPROVED",
    "body": f"{MARKER}: PASS@{AD_HEAD}",
    "commit_id": AD_HEAD,
    "submitted_at": "2026-12-02T16:20:05Z",
    "user": {"login": GEMINI_BOT},
}
# AD#5933 review 6156549612: APPROVED with no parseable marker token at all.
AD_APPROVED_BARE_REVIEW = {
    "state": "APPROVED",
    "body": "**Independent review: accepted at exact head**",
    "commit_id": AD_HEAD,
    "submitted_at": "2026-12-02T18:40:00Z",
    "user": {"login": CLAUDE_BOT},
}
# UD#16154 control comments (7355274723, 7360795543): plain hyphenated model tokens.
UD_PASS_COMMENTS = [
    _comment(
        GEMINI_BOT,
        f"### {MARKER} (desk-ud / `gemini`) — Verdict: `PASS @{UD_HEAD}`\n",
        "2026-12-02T18:52:08Z",
    ),
    _comment(
        CODEX_BOT,
        f"### {MARKER} (desk-ud / `qwen3.8-flash`) — Verdict: `PASS @{UD_HEAD}`\n",
        "2026-12-02T22:30:51Z",
    ),
]
# RD#4805: hub relay objection 7290915181 (no marker, structured STAFF_RESULT line) and
# the later Claude PASS comment 7291414666 at the same head.
RD_VETO_COMMENT = _comment(
    HUB_BOT,
    "Exact-head review relay (run-329f0d5254a5) at `bbe2c18a`:\n\n"
    "[BLOCKING] `_latest_withdrawals()` model-only key allows cross-bot collision.\n\n"
    "STAFF_RESULT: review changes #4805 @bbe2c18\n",
    "2026-11-30T20:26:19Z",
)
RD_PASS_COMMENT = _comment(
    CLAUDE_BOT,
    f"### {MARKER} (desk-rd / `claude-sonnet-4-6`) — Verdict: `PASS @{RD_HEAD}`\n",
    "2026-11-30T20:44:56Z",
)


def _hold(reader: SimpleNamespace, comments: list[dict[str, object]], head: str, author: str) -> list[str]:
    reviews = list(reader.parse_issue_comments(comments))
    return reader.independent_review_hold_reason(reviews, head_sha=head, author_model=author)


# ------------------------------------------------------- AD#5933: contradictory hold


def test_ad5933_spaced_model_display_name_pass_clears_the_gate(reader: SimpleNamespace) -> None:
    rows = reader.parse_issue_comments([AD_SPACED_MODEL_COMMENT])
    assert [row.verdict for row in rows] == ["PASS"]
    assert reader.independent_review_hold_reason(rows, head_sha=AD_HEAD, author_model="cursor") == []


def test_ad5933_spaced_model_veto_from_same_author_family_still_binds(reader: SimpleNamespace) -> None:
    """The login fallback must not let a Google bot answer a Google-authored head."""
    veto = _comment(
        GEMINI_BOT,
        f"### {MARKER} (Antigravity WSL / Gemini 4 Neon High)\n\nFIX-NEEDED@{AD_HEAD}\n",
        "2026-12-02T17:04:47Z",
    )
    rows = reader.parse_issue_comments([veto])
    reasons = reader.independent_review_hold_reason(rows, head_sha=AD_HEAD, author_model="agy-desk-001")
    assert reasons


def test_ad5933_hub_relay_without_named_provider_does_not_self_clear(reader: SimpleNamespace) -> None:
    """A hub-relay marker whose model token is unparseable names no independent provider."""
    hub = _comment(
        HUB_BOT,
        f"### {MARKER} (Antigravity WSL / Gemini 4 Neon High)\n\nPASS@{AD_HEAD}\n",
        "2026-12-02T17:04:47Z",
    )
    reasons = _hold(reader, [hub], AD_HEAD, "cursor")
    assert reasons and "no independent exact-head verdict" in reasons[0]


def test_ad5933_approved_reviews_clear_the_live_guard(reader: SimpleNamespace) -> None:
    """The live guard reads the Reviews surface; an APPROVED from a cross-family bot binds."""
    reviews = list(reader.parse_issue_comments([AD_SPACED_MODEL_COMMENT]))
    reviews += list(reader.parse_github_reviews([AD_APPROVED_MARKER_REVIEW]))
    assert reader.independent_review_hold_reason(reviews, head_sha=AD_HEAD, author_model="cursor") == []


def test_ad5933_fleet_author_fails_closed_in_the_shepherd(reader: SimpleNamespace) -> None:
    """FC-021 (#5147): a shared fleet App author is unattributable, so no PASS is independent.

    The Signal 5 guard copy decides on the declared author model alone (this call does not
    give it the author login), so it still clears; the shepherd now holds.
    """
    from coordination.merge_shepherd_exact_head import (
        collect_review_passes_from_comments,
        collect_review_passes_from_github_reviews,
        pass_at_head,
    )

    graphql_comments = [
        {
            "body": str(AD_SPACED_MODEL_COMMENT["body"]),
            "createdAt": "2026-12-02T17:04:47Z",
            "author": {"login": GEMINI_BOT},
        }
    ]
    graphql_reviews = [
        {
            "state": str(r["state"]),
            "body": str(r["body"]),
            "commit": {"oid": str(r["commit_id"])},
            "submittedAt": str(r["submitted_at"]),
            "author": {"login": str((r["user"] or {}).get("login"))},
        }
        for r in (AD_APPROVED_MARKER_REVIEW, AD_APPROVED_BARE_REVIEW)
    ]
    passes = [
        *collect_review_passes_from_comments(graphql_comments, 5933, author_login="d-sorggeneralagent[bot]"),
        *collect_review_passes_from_github_reviews(graphql_reviews, 5933, author_login="d-sorggeneralagent[bot]"),
    ]
    shepherd_ok, _ = pass_at_head(passes, pr=5933, head_sha=AD_HEAD, now=_NOW)
    guard_rows = [
        *reader.parse_issue_comments([AD_SPACED_MODEL_COMMENT]),
        *reader.parse_github_reviews([AD_APPROVED_MARKER_REVIEW]),
    ]
    guard_reasons = reader.independent_review_hold_reason(
        guard_rows,
        head_sha=AD_HEAD,
        author_model="cursor",
    )
    assert shepherd_ok is False
    assert guard_reasons == []


# ------------------------------------------------------------- UD#16154: eligible


def test_ud16154_plain_token_control_still_clears(reader: SimpleNamespace) -> None:
    assert _hold(reader, UD_PASS_COMMENTS, UD_HEAD, "claude") == []


# ----------------------------------------------------------- RD#4805: blocking veto


def test_rd4805_structured_staff_result_veto_binds_before_a_later_pass(
    reader: SimpleNamespace,
) -> None:
    rows = list(reader.parse_issue_comments([RD_VETO_COMMENT, RD_PASS_COMMENT], pr_number=4805))
    assert any(row.verdict in {"FIX-NEEDED", "BLOCKED"} for row in rows)
    reasons = reader.independent_review_hold_reason(rows, head_sha=RD_HEAD, author_model="qwen-rd-4804-review-trust")
    assert reasons


def test_rd4805_veto_bound_to_another_pr_number_does_not_bind(reader: SimpleNamespace) -> None:
    rows = list(reader.parse_issue_comments([RD_PASS_COMMENT], pr_number=4805))
    assert [row.verdict for row in rows] == ["PASS"]
    other_pr = _comment(HUB_BOT, "STAFF_RESULT: review changes #9999 @bbe2c18\n", "2026-11-30T20:26:19Z")
    rows = list(reader.parse_issue_comments([other_pr, RD_PASS_COMMENT], pr_number=4805))
    assert [row.verdict for row in rows] == ["PASS"]


def test_rd4805_staff_result_approve_from_familyless_hub_does_not_clear(reader: SimpleNamespace) -> None:
    approve = _comment(HUB_BOT, "STAFF_RESULT: review approve #4805 @bbe2c18\n", "2026-11-30T20:26:19Z")
    reasons = reader.independent_review_hold_reason(
        reader.parse_issue_comments([approve], pr_number=4805),
        head_sha=RD_HEAD,
        author_model="qwen-rd-4804-review-trust",
    )
    assert reasons and "no independent exact-head verdict" in reasons[0]


# ------------------------------------- #4885: one verdict rule for shepherd and guard

AUTHOR_BOT = "d-sorgcursoragent[bot]"


def _shepherd_ok(reviews: list[dict[str, object]], head: str, *, pr: int = 5933) -> bool:
    """The shepherd's decision on REST-shaped reviews, translated to its GraphQL shape."""
    from coordination.merge_shepherd_exact_head import collect_review_passes_from_github_reviews, pass_at_head

    graphql = [
        {
            "state": str(r["state"]),
            "body": str(r["body"]),
            "commit": {"oid": str(r["commit_id"])},
            "submittedAt": str(r["submitted_at"]),
            "author": {"login": str((r["user"] or {}).get("login"))},  # type: ignore[union-attr]
        }
        for r in reviews
    ]
    passes = collect_review_passes_from_github_reviews(graphql, pr, author_login=AUTHOR_BOT)
    ok, _ = pass_at_head(passes, pr=pr, head_sha=head, now=_NOW)
    return ok


def _guard_ok(reader: SimpleNamespace, reviews: list[dict[str, object]], head: str) -> bool:
    rows = reader.parse_github_reviews(reviews)
    return reader.independent_review_hold_reason(rows, head_sha=head, author_model="cursor") == []


def _rest_review(state: str, body: str, login: str, *, sha: str = AD_HEAD) -> dict[str, object]:
    return {
        "state": state,
        "body": body,
        "commit_id": sha,
        "submitted_at": "2026-12-02T18:40:00Z",
        "user": {"login": login},
    }


SPACED_EXPLICIT_PASS = f"## {MARKER} (Antigravity WSL / Gemini 4 Neon High)\n\n- **Verdict:** PASS@{AD_HEAD}\n"


def test_spaced_model_explicit_pass_review_clears_both(reader: SimpleNamespace) -> None:
    reviews = [_rest_review("APPROVED", SPACED_EXPLICIT_PASS, GEMINI_BOT)]
    assert _shepherd_ok(reviews, AD_HEAD) is True
    assert _guard_ok(reader, reviews, AD_HEAD) is True


@pytest.mark.parametrize(
    "body",
    ["", "Looks good to me", "**Independent review: accepted at exact head**", f"LGTM, PASS@{AD_HEAD}"],
)
def test_plain_github_approval_clears_neither(reader: SimpleNamespace, body: str) -> None:
    """An APPROVED state is not evidence; only the marker verdict pinned to a commit is."""
    reviews = [_rest_review("APPROVED", body, CLAUDE_BOT)]
    assert _shepherd_ok(reviews, AD_HEAD) is False
    assert _guard_ok(reader, reviews, AD_HEAD) is False


def test_explicit_pass_pinned_to_another_commit_clears_neither(reader: SimpleNamespace) -> None:
    body = f"## {MARKER} (desk / `claude-sonnet-4-6`)\n\nVERDICT: PASS@{'f' * 40}\n"
    reviews = [_rest_review("APPROVED", body, CLAUDE_BOT)]
    assert _shepherd_ok(reviews, AD_HEAD) is False
    assert _guard_ok(reader, reviews, AD_HEAD) is False


def test_unauthenticated_explicit_pass_clears_neither(reader: SimpleNamespace) -> None:
    reviews = [_rest_review("APPROVED", SPACED_EXPLICIT_PASS, "random-contributor")]
    assert _shepherd_ok(reviews, AD_HEAD) is False
    assert _guard_ok(reader, reviews, AD_HEAD) is False


def test_quoted_explicit_pass_clears_neither(reader: SimpleNamespace) -> None:
    quoted = "\n".join(f"> {line}" for line in SPACED_EXPLICIT_PASS.splitlines())
    reviews = [_rest_review("APPROVED", quoted, GEMINI_BOT)]
    assert _shepherd_ok(reviews, AD_HEAD) is False


def test_standing_veto_outranks_a_later_explicit_pass_in_both(reader: SimpleNamespace) -> None:
    veto = _rest_review("CHANGES_REQUESTED", f"## {MARKER} (desk / `gpt-5.2`)\n\nFIX-NEEDED@{AD_HEAD}\n", CODEX_BOT)
    veto["submitted_at"] = "2026-12-02T17:00:00Z"
    reviews = [veto, _rest_review("APPROVED", SPACED_EXPLICIT_PASS, GEMINI_BOT)]
    assert _shepherd_ok(reviews, AD_HEAD) is False
    assert _guard_ok(reader, reviews, AD_HEAD) is False
