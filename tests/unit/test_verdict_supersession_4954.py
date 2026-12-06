"""A reviewer's own later PASS at a head supersedes its veto, and a labelled unmarked PASS binds (#4954).

Two ``automerge-guard`` false dequeues on 2026-12-06:

- ``D-sorganization/AffineDrift#5990`` at ``bd76866f1325`` — ``d-sorgclaudeagent[bot]`` filed a
  ``CHANGES_REQUESTED`` review at 08:09:58Z, then posted three ``APPROVED`` reviews on the very
  same commit at 08:16:31Z, 09:06:57Z and 11:38:08Z. Only a ``WITHDRAWN`` retired the objection, so
  Signal 5 kept reporting ``independent exact-head review is FIX-NEEDED`` and the PR left the queue
  at 08:30:31Z, 09:30:31Z and 12:12:24Z.
- ``D-sorganization/Gasification_Model#6032`` at ``e48871072125`` — ``d-sorggeminiagent[bot]``
  posted an ``APPROVED`` review whose body declared ``VERDICT: PASS @<sha>`` with no
  ``Independent Exact-Head Acceptance Review`` heading. Neither parser read it, so the guard
  dequeued 25 minutes later citing ``no_independent_verdict_at_head``.

The #4778/#4782/#4885 guard rails stay load-bearing: a *different* reviewer's PASS still cannot
silence an objection, the hub relay login still names no provider, and a bare ``APPROVED`` click
with no verdict declaration is still not evidence.
"""

from __future__ import annotations

import pytest

from scripts import automerge_guard
from shared_scripts.independent_exact_head_review import (
    INDEPENDENT_REVIEW_MARKER,
    independent_review_hold_reason,
    latest_independent_verdict_at_head,
    parse_github_reviews,
    parse_issue_comments,
    unresolved_veto_at_head,
    withdrawn_reviewer_models,
)

pytestmark = pytest.mark.unit

CLAUDE_BOT = "d-sorgclaudeagent[bot]"
GEMINI_BOT = "d-sorggeminiagent[bot]"
GENERAL_BOT = "d-sorggeneralagent[bot]"
HUB_BOT = "d-sorg-runner-dashboard[bot]"

#: AffineDrift#5990's head while the guard dequeued it three times.
AD_HEAD = "bd76866f1325a3f4c7d9e0b12558cc4d6e7f8091"  # pragma: allowlist secret
#: Gasification_Model#6032's head at the missed approval.
GM_HEAD = "e48871072125c7d93442d5d0f03b0bc5825108ac"  # pragma: allowlist secret
OTHER_HEAD = "9" * 40

#: Neither author is in the approving bot's provider family, so both approvals are independent.
AD_AUTHOR = "gpt-5.2-codex"
GM_AUTHOR = "claude-opus-5-5"


def _review(
    state: str,
    body: str,
    login: str,
    at: str,
    *,
    sha: str = AD_HEAD,
) -> dict[str, object]:
    """One entry of the REST ``/pulls/{pr}/reviews`` surface."""
    return {
        "state": state,
        "body": body,
        "commit_id": sha,
        "submitted_at": at,
        "html_url": f"https://github.com/D-sorganization/AffineDrift/pull/5990#pullrequestreview-{at}",
        "user": {"login": login},
    }


def _marker(verdict: str, model: str, sha: str = AD_HEAD) -> str:
    return f"## {INDEPENDENT_REVIEW_MARKER} (desk-ad / `{model}`)\n\nVERDICT: {verdict} @{sha}\n"


def _rows(*reviews: dict[str, object]) -> list:
    return list(parse_github_reviews(list(reviews)))


def _unmarked(body: str, sha: str) -> str:
    """A verdict declaration with no marker heading, in the shape #6032's reviewer typed."""
    return f"{body}\nSTAFF_RESULT: PASS\n"


def _ad5990_reviews() -> list[dict[str, object]]:
    """The receipt shape: a marker veto, then a markerless approval on the same commit."""
    return [
        _review("CHANGES_REQUESTED", _marker("FIX-NEEDED", "claude-opus-4-5"), CLAUDE_BOT, "2026-12-06T08:09:58Z"),
        _review("APPROVED", _unmarked(f"VERDICT: PASS @{AD_HEAD}", AD_HEAD), CLAUDE_BOT, "2026-12-06T08:16:31Z"),
    ]


def _gm6032_review(body: str, login: str = GEMINI_BOT) -> dict[str, object]:
    return _review("APPROVED", body, login, "2026-12-06T10:04:18Z", sha=GM_HEAD)


# ── Finding 1: the reviewer's own later PASS is its last word at that head ────


def test_the_objecting_reviewer_s_later_approval_supersedes_its_veto() -> None:
    """AffineDrift#5990: the same bot cleared its own objection without filing a WITHDRAWN."""
    rows = _rows(*_ad5990_reviews())
    assert unresolved_veto_at_head(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR) is None
    assert latest_independent_verdict_at_head(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR)[0] == "PASS"
    assert independent_review_hold_reason(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR) == []


def test_a_marker_bearing_self_approval_also_supersedes_a_marker_veto() -> None:
    """The same model token under the same App login is one reviewer."""
    rows = _rows(
        _review("CHANGES_REQUESTED", _marker("FIX-NEEDED", "claude-opus-4-5"), CLAUDE_BOT, "2026-12-06T08:09:58Z"),
        _review("APPROVED", _marker("PASS", "claude-opus-4-5"), CLAUDE_BOT, "2026-12-06T09:06:57Z"),
    )
    assert independent_review_hold_reason(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR) == []


def test_the_supersession_clears_the_guard_s_conflicting_verdict_hold_too() -> None:
    """Signal 5 alone is not enough: ``_conflicting_verdict_reasons`` must stop holding the head.

    It reads :func:`withdrawn_reviewer_models`, so a veto its own reviewer answered has to leave
    that set as well, or the guard dequeues with a different sentence and the PR never arms.
    """
    rows = _rows(*_ad5990_reviews())
    assert withdrawn_reviewer_models(rows, head_sha=AD_HEAD) == frozenset({"claude-opus-4-5"})
    assert automerge_guard._conflicting_verdict_reasons(rows, AD_HEAD) == []


def test_a_second_reviewer_s_pass_still_cannot_void_the_objection() -> None:
    """The #4778 guard rail: UD#16059 merged when a shallow PASS outranked a detailed objection."""
    rows = _rows(
        _review("CHANGES_REQUESTED", _marker("FIX-NEEDED", "claude-opus-4-5"), CLAUDE_BOT, "2026-12-06T08:09:58Z"),
        _review("APPROVED", _unmarked(f"VERDICT: PASS @{AD_HEAD}", AD_HEAD), GEMINI_BOT, "2026-12-06T08:16:31Z"),
    )
    veto = unresolved_veto_at_head(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR)
    assert veto is not None and veto.verdict == "FIX-NEEDED"
    assert independent_review_hold_reason(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR) == [
        f"independent exact-head review is FIX-NEEDED at {AD_HEAD}"
    ]


def test_an_earlier_self_approval_does_not_supersede_a_later_objection() -> None:
    """Ordering is the reviewer's own: approve, then object, and the objection stands (#4782)."""
    rows = _rows(
        _review("APPROVED", _unmarked(f"VERDICT: PASS @{AD_HEAD}", AD_HEAD), CLAUDE_BOT, "2026-12-06T08:00:00Z"),
        _review("CHANGES_REQUESTED", _marker("FIX-NEEDED", "claude-opus-4-5"), CLAUDE_BOT, "2026-12-06T08:09:58Z"),
    )
    assert unresolved_veto_at_head(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR) is not None
    assert independent_review_hold_reason(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR)


def test_a_self_approval_at_the_same_instant_supersedes_nothing() -> None:
    """Equal timestamps cannot prove the approval answered the objection: fail closed."""
    stamp = "2026-12-06T08:09:58Z"
    rows = _rows(
        _review("CHANGES_REQUESTED", _marker("FIX-NEEDED", "claude-opus-4-5"), CLAUDE_BOT, stamp),
        _review("APPROVED", _unmarked(f"VERDICT: PASS @{AD_HEAD}", AD_HEAD), CLAUDE_BOT, stamp),
    )
    assert unresolved_veto_at_head(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR) is not None


def test_two_models_on_the_hub_relay_login_stay_two_reviewers() -> None:
    """The hub App republishes other providers, so its login names nobody (#4782)."""
    rows = parse_issue_comments(
        [
            {"body": _marker("FIX-NEEDED", "gpt-99"), "created_at": "2026-12-06T08:09:58Z", "user": {"login": HUB_BOT}},
            {"body": _marker("PASS", "claude-4.6"), "created_at": "2026-12-06T08:16:31Z", "user": {"login": HUB_BOT}},
        ]
    )
    assert unresolved_veto_at_head(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR) is not None
    assert withdrawn_reviewer_models(rows, head_sha=AD_HEAD) == frozenset()


def test_a_relayed_self_pass_under_one_model_token_supersedes_nothing() -> None:
    """#4746 stays load-bearing: the hub relay's own later PASS is not a retraction.

    This is replay (b) verbatim — same model token, same publisher login, one head, no push.
    Only an App login can authenticate a lane, and the hub's names no provider, so a review gate
    may not be released by a verdict pair it republished itself.
    """
    rows = parse_issue_comments(
        [
            {"body": _marker("FIX-NEEDED", "gpt-99"), "created_at": "2026-11-27T10:00:00Z", "user": {"login": HUB_BOT}},
            {"body": _marker("PASS", "gpt-99"), "created_at": "2026-11-27T12:00:00Z", "user": {"login": HUB_BOT}},
        ]
    )
    assert unresolved_veto_at_head(rows, head_sha=AD_HEAD, author_model="codex") is not None
    assert withdrawn_reviewer_models(rows, head_sha=AD_HEAD) == frozenset()
    assert automerge_guard._conflicting_verdict_reasons(rows, AD_HEAD)


def test_a_self_approval_on_another_commit_supersedes_nothing() -> None:
    """Only the exact head answers an objection pinned to that head."""
    rows = _rows(
        _review("CHANGES_REQUESTED", _marker("FIX-NEEDED", "claude-opus-4-5"), CLAUDE_BOT, "2026-12-06T08:09:58Z"),
        _review(
            "APPROVED",
            _unmarked(f"VERDICT: PASS @{OTHER_HEAD}", OTHER_HEAD),
            CLAUDE_BOT,
            "2026-12-06T08:16:31Z",
            sha=OTHER_HEAD,
        ),
    )
    veto = unresolved_veto_at_head(rows, head_sha=AD_HEAD, author_model=AD_AUTHOR)
    assert veto is not None and veto.verdict == "FIX-NEEDED"


# ── Finding 2: a labelled unmarked PASS on a formal approval binds ────────────


def test_a_trusted_bot_s_unmarked_labelled_pass_is_an_exact_head_verdict() -> None:
    rows = _rows(_gm6032_review(_unmarked(f"VERDICT: PASS @{GM_HEAD}", GM_HEAD)))
    assert [(row.verdict, row.head_sha, row.reviewer_login) for row in rows] == [("PASS", GM_HEAD, GEMINI_BOT)]
    assert independent_review_hold_reason(rows, head_sha=GM_HEAD, author_model=GM_AUTHOR) == []
    assert latest_independent_verdict_at_head(rows, head_sha=GM_HEAD, author_model=GM_AUTHOR)[0] == "PASS"


@pytest.mark.parametrize(
    "body",
    [
        f"VERDICT: PASS @{GM_HEAD}",
        f"**VERDICT: PASS @{GM_HEAD}**",
        f"- Verdict: `PASS @{GM_HEAD}`",
        f"### VERDICT: **PASS** @ {GM_HEAD}",
        f"VERDICT: pass @{GM_HEAD[:12]}",
    ],
)
def test_a_verdict_declaration_binds_whatever_decoration_wraps_it(body: str) -> None:
    assert [row.verdict for row in _rows(_gm6032_review(body))] == ["PASS"]


def test_an_unmarked_pass_from_the_author_s_own_provider_family_still_holds() -> None:
    """Independence is still required: a Google bot may not clear a Google lane's head."""
    rows = _rows(_gm6032_review(_unmarked(f"VERDICT: PASS @{GM_HEAD}", GM_HEAD)))
    assert independent_review_hold_reason(rows, head_sha=GM_HEAD, author_model="agy-desk-001")


def test_a_bare_approved_click_remains_no_evidence() -> None:
    """#4885 stands: the review state alone proves nobody pinned a verdict to a commit."""
    for body in ("", "Looks good to me", "**Independent review: accepted at exact head**", f"LGTM, PASS@{GM_HEAD}"):
        assert _rows(_gm6032_review(body)) == [], body


def test_an_unmarked_pass_from_the_hub_relay_names_no_provider() -> None:
    rows = _rows(_gm6032_review(_unmarked(f"VERDICT: PASS @{GM_HEAD}", GM_HEAD), HUB_BOT))
    assert rows == []
    assert independent_review_hold_reason(rows, head_sha=GM_HEAD, author_model=GM_AUTHOR)


def test_an_unmarked_pass_from_a_veto_only_or_untrusted_login_binds_nothing() -> None:
    for login in (GENERAL_BOT, "random-contributor"):
        assert _rows(_gm6032_review(_unmarked(f"VERDICT: PASS @{GM_HEAD}", GM_HEAD), login)) == [], login


def test_a_quoted_or_fenced_unmarked_pass_binds_nothing() -> None:
    quoted = "\n".join(f"> {line}" for line in f"VERDICT: PASS @{GM_HEAD}".splitlines())
    assert _rows(_gm6032_review(quoted)) == []
    assert _rows(_gm6032_review(f"```\nVERDICT: PASS @{GM_HEAD}\n```\n")) == []


def test_an_unmarked_pass_naming_a_different_commit_than_the_review_binds_nothing() -> None:
    """GitHub attests which commit was approved; a declaration about another commit contradicts it."""
    rows = _rows(_gm6032_review(_unmarked(f"VERDICT: PASS @{OTHER_HEAD}", GM_HEAD)))
    assert rows == []
    assert independent_review_hold_reason(rows, head_sha=GM_HEAD, author_model=GM_AUTHOR)


def test_a_declared_veto_on_an_approved_review_is_not_read_as_a_pass() -> None:
    assert _rows(_gm6032_review(_unmarked(f"VERDICT: FIX-NEEDED @{GM_HEAD}", GM_HEAD))) == []


def test_a_commented_review_still_needs_the_marker_block() -> None:
    """The fallback is the formal-approval surface only; COMMENTED stays marker-only."""
    assert _rows(_review("COMMENTED", f"VERDICT: PASS @{AD_HEAD}", CLAUDE_BOT, "2026-12-06T08:16:31Z")) == []


def test_both_issue_receipts_resolve_without_a_hold() -> None:
    for reviews, head, author in (
        (_ad5990_reviews(), AD_HEAD, AD_AUTHOR),
        ([_gm6032_review(_unmarked(f"VERDICT: PASS @{GM_HEAD}", GM_HEAD))], GM_HEAD, GM_AUTHOR),
    ):
        rows = _rows(*reviews)
        assert independent_review_hold_reason(rows, head_sha=head, author_model=author) == []
