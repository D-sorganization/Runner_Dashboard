"""#5076: a fleet reviewer App's formal APPROVED review binds in the WP-1 variants lanes type.

Two live evictions (2026-12-09) reported ``no_independent_verdict_at_head`` although an
independent fleet reviewer App had submitted a GitHub ``APPROVED`` review pinned to the head:

- ``D-sorganization/Runner_Dashboard#5073`` at ``95514d69``: ``d-sorgclaudeagent[bot]`` opened
  with ``WP-1 exact-head acceptance review — head 95514d69.`` and ended with
  ``**Verdict:** Approved.``.
- ``D-sorganization/Gasification_Model#6077`` at ``35058efd``: ``d-sorggeminiagent[bot]`` titled
  it ``## Independent Exact-Head WP-1 Acceptance Review`` (the marker with ``WP-1`` inserted)
  and declared ``- **Verdict:** **PASS** (`APPROVED`) @35058efd...`` (a parenthetical between
  the verdict word and the ``@sha``).

The #4885/#4954 guard rails stay load-bearing: an APPROVED *state* alone is still no evidence,
a declared SHA contradicting the review's ``commit_id`` binds nothing (GitHub re-anchored the
GM#6077 review to ``8445c931`` when a newer commit was pushed), and the hub relay or any
non-fleet login names no provider.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from shared_scripts.independent_exact_head_review import (
    independent_review_hold_reason,
    latest_independent_verdict_at_head,
    parse_github_reviews,
)

pytestmark = pytest.mark.unit

CLAUDE_BOT = "d-sorgclaudeagent[bot]"
GEMINI_BOT = "d-sorggeminiagent[bot]"
CODEX_BOT = "d-sorgcodexagent[bot]"
GENERAL_BOT = "d-sorgeneralagent[bot]"
HUB_BOT = "d-sorg-runner-dashboard[bot]"

RD_HEAD = "95514d69bc75925f7fab1723f9b324cf5a15f423"  # pragma: allowlist secret
GM_HEAD = "35058efda9df9d9f53214c557c28aabf2ee7021f"  # pragma: allowlist secret
#: GitHub re-anchors a review to the new head when a commit is pushed after it was submitted.
GM_REANCHORED = "8445c93158803d66c6bbc58ec90520d281fb102b"  # pragma: allowlist secret
OTHER_HEAD = "9" * 40

#: Both receipts were filed 2026-12-09; the shepherd's 72h pass TTL is measured from here.
_NOW = datetime(2026, 12, 9, 16, 0, tzinfo=UTC)

#: Both PRs were authored by ``d-sorgcodexagent[bot]``, so an OpenAI family author model.
AUTHOR_MODEL = "gpt-5.2-codex"

#: RD#5073 review 6262720802, verbatim (opening head declaration + trailing prose verdict).
#: Split into pieces only to satisfy the line-length limit; the concatenation is the body.
RD5073_BODY = (
    "WP-1 exact-head acceptance review — head 95514d69.\n\n"
    "**Scope:** `backend/coordination/merge_shepherd_requeue.py` + new test file + change fragment.\n\n"
    "**Correctness:** The updated `_OWNER_UNARMED` regex correctly gates `do not (?:requeue|arm)` behind "
    r"fixed-width negative lookbehinds `(?<!\bI\s)(?<!\bWe\s)` so first-person author handoffs (e.g. "
    r'"I do not arm or merge this PR myself.") are not treated as owner holds. The imperative forms — '
    "`leave/stay/keep/remain unarmed` and bare `do not (re)arm` — remain active holds.\n\n"
    "**Tests:** New TDD suite in `tests/coordination/test_merge_shepherd_requeue.py` parametrizes 5 "
    "first-person variants (must return False) and 8 imperative variants (must return True), plus "
    "owner-login paths. All 38 CI checks are green.\n\n"
    "**Verdict:** Approved. The fix is minimal, fail-safe (unchanged imperative paths), and fully covered "
    "by regression tests."
)

#: GM#6077 review 6261499604, verbatim (WP-1 marker variant + parenthetical PASS).
#: Split into pieces only to satisfy the line-length limit; the concatenation is the body.
GM6077_BODY = (
    "## Independent Exact-Head WP-1 Acceptance Review\n\n"
    "- **Target:** `D-sorganization/Gasification_Model#6077`\n"
    "- **Exact Head SHA:** `35058efda9df9d9f53214c557c28aabf2ee7021f`\n"
    "- **Verdict:** **PASS** (`APPROVED`) @35058efda9df9d9f53214c557c28aabf2ee7021f\n\n"
    "### Findings\n"
    "- **Independence:** Author is `d-sorgcodexagent[bot]` (plus `openbotgit[bot]` merge and "
    "`Claude Code` touch commit); zero commits authored or fixed by Gemini/AGY.\n"
    "- **Diff review (5 files):**\n"
    "  - `src/integrated_process_simulator/kinetic_models/kinetics_wu.py`: "
    "`WuKineticParams.__post_init__` and `AshInterferenceModel.__post_init__` enforce fail-closed DbC "
    "preconditions via `core.contracts` helpers (`check_positive`, `check_non_negative`, `check_range`, "
    "`check_fraction`, `require`), all rejecting booleans and non-finite inputs; "
    "`_validate_gasification_inputs` adds `check_finite(X_char, ...)` while preserving documented "
    "finite clipping.\n"
    "  - `tests/unit/test_kinetics_wu_validation.py`: comprehensive parametrized coverage of "
    "constructor and rate boundary preconditions and valid bounds.\n"
    "  - `tests/shared_contracts/test_tools_import_canonicalization.py` & "
    "`tests/unit/api/test_sim_run_worker.py`: hardened non-regular/symlink/cache traversal and "
    "deterministic barrier synchronization in concurrency-limit test.\n"
    "  - `changes/5289-fail-closed-dbc-validation-for-the-wu-ch.md`: accurate change fragment "
    "referencing #5289.\n"
    "- **Checks & holds:** 43/43 non-skipped checks green (0 failing, 0 cancelled, 0 pending), "
    "`mergeStateStatus=CLEAN`, no hold labels or body holds, exact head `35058efda9df` absent from "
    "`arm-refusals.json`."
)


def _review(
    state: str,
    body: str,
    login: str,
    at: str,
    *,
    sha: str,
) -> dict[str, object]:
    """One entry of the REST ``/pulls/{pr}/reviews`` surface."""
    return {
        "state": state,
        "body": body,
        "commit_id": sha,
        "submitted_at": at,
        "html_url": f"https://github.com/D-sorganization/X/pull/1#pullrequestreview-{at}",
        "user": {"login": login},
    }


def _rd5073_review(*, sha: str = RD_HEAD, login: str = CLAUDE_BOT, body: str = RD5073_BODY) -> dict[str, object]:
    return _review("APPROVED", body, login, "2026-12-09T14:55:52Z", sha=sha)


def _gm6077_review(*, sha: str = GM_HEAD, login: str = GEMINI_BOT, body: str = GM6077_BODY) -> dict[str, object]:
    return _review("APPROVED", body, login, "2026-12-09T13:52:54Z", sha=sha)


def _rows(*reviews: dict[str, object]) -> list:
    return list(parse_github_reviews(list(reviews)))


def _shepherd_ok(reviews: list[dict[str, object]], head: str, *, pr: int, author_login: str = CODEX_BOT) -> bool:
    """The shepherd's decision on REST-shaped reviews, translated to its GraphQL shape."""
    from coordination.merge_shepherd_exact_head import (
        collect_review_passes_from_github_reviews,
        pass_at_head,
    )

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
    passes = collect_review_passes_from_github_reviews(graphql, pr, author_login=author_login)
    ok, _ = pass_at_head(passes, pr=pr, head_sha=head, now=_NOW)
    return ok


# ── The two live receipts bind on both surfaces ──────────────────────────────


def test_rd5073_head_declaration_and_approved_verdict_is_an_exact_head_pass() -> None:
    rows = _rows(_rd5073_review())
    assert [(row.verdict, row.head_sha, row.reviewer_login) for row in rows] == [("PASS", RD_HEAD, CLAUDE_BOT)]
    assert independent_review_hold_reason(rows, head_sha=RD_HEAD, author_model=AUTHOR_MODEL) == []
    assert latest_independent_verdict_at_head(rows, head_sha=RD_HEAD, author_model=AUTHOR_MODEL)[0] == "PASS"


def test_gm6077_wp1_marker_and_parenthetical_pass_is_an_exact_head_pass() -> None:
    rows = _rows(_gm6077_review())
    assert [(row.verdict, row.head_sha, row.reviewer_login) for row in rows] == [("PASS", GM_HEAD, GEMINI_BOT)]
    assert independent_review_hold_reason(rows, head_sha=GM_HEAD, author_model=AUTHOR_MODEL) == []
    assert latest_independent_verdict_at_head(rows, head_sha=GM_HEAD, author_model=AUTHOR_MODEL)[0] == "PASS"


@pytest.mark.parametrize(
    ("review", "head", "pr"),
    [(_rd5073_review(), RD_HEAD, 5073), (_gm6077_review(), GM_HEAD, 6077)],
)
def test_both_surfaces_agree_on_both_receipts(review: dict[str, object], head: str, pr: int) -> None:
    """#4884: the shepherd may not record ``exact_head_pass`` while Signal 5 holds the head."""
    rows = _rows(review)
    assert independent_review_hold_reason(rows, head_sha=head, author_model=AUTHOR_MODEL) == []
    assert _shepherd_ok([review], head, pr=pr) is True


# ── Fail-closed invariants (#4885, #4954) ───────────────────────────────────


def test_pr5189_phrasing_and_approve_verdict_bind_on_both_surfaces() -> None:
    """#5192/#5193: PR 5189 review 6425764615 phrasing ('Exact-head re-review at `<short>`',
    'Head is still `<short>`') with 'Verdict: APPROVE.' is a PASS on both the automerge-guard
    parser and the mirrored merge-shepherd parser."""
    short = RD_HEAD[:8]
    body = (
        f"Exact-head re-review at `{short}` (lane claude-lane-3391).\n\n"
        f"- Head is still `{short}`, the commit reviewed. The code is unchanged.\n\n"
        "Verdict: APPROVE."
    )
    review = _review("APPROVED", body, CLAUDE_BOT, "2026-12-09T14:55:52Z", sha=RD_HEAD)
    rows = _rows(review)
    assert [(row.verdict, row.head_sha, row.reviewer_login) for row in rows] == [("PASS", RD_HEAD, CLAUDE_BOT)]
    assert independent_review_hold_reason(rows, head_sha=RD_HEAD, author_model=AUTHOR_MODEL) == []
    assert _shepherd_ok([review], RD_HEAD, pr=5189) is True


def test_gm6077_reanchored_to_a_later_commit_binds_nothing() -> None:
    """#4954: the declaration names another head than the commit GitHub attests."""
    rows = _rows(_gm6077_review(sha=GM_REANCHORED))
    assert rows == []
    assert independent_review_hold_reason(rows, head_sha=GM_REANCHORED, author_model=AUTHOR_MODEL)
    assert _shepherd_ok([_gm6077_review(sha=GM_REANCHORED)], GM_REANCHORED, pr=6077) is False


def test_rd5073_declared_head_must_match_the_review_commit() -> None:
    rows = _rows(_rd5073_review(sha=OTHER_HEAD))
    assert rows == []
    assert independent_review_hold_reason(rows, head_sha=OTHER_HEAD, author_model=AUTHOR_MODEL)


@pytest.mark.parametrize("login", [HUB_BOT, GENERAL_BOT, "random-contributor"])
def test_only_a_fleet_reviewer_app_login_can_bind(login: str) -> None:
    assert _rows(_rd5073_review(login=login)) == []
    assert _rows(_gm6077_review(login=login)) == []
    assert _shepherd_ok([_gm6077_review(login=login)], GM_HEAD, pr=6077) is False


@pytest.mark.parametrize(
    "body",
    [
        "",
        "Looks good to me",
        "LGTM",
        f"LGTM, PASS@{RD_HEAD}",
        "**Independent review: accepted at exact head**",
    ],
)
def test_a_generic_approval_without_a_verdict_declaration_binds_nothing(body: str) -> None:
    assert _rows(_rd5073_review(body=body)) == []
    assert _rows(_gm6077_review(body=body)) == []


def test_an_approved_verdict_without_a_head_declaration_binds_nothing() -> None:
    assert _rows(_rd5073_review(body="**Verdict:** Approved.")) == []


def test_conflicting_head_declarations_fail_closed() -> None:
    body = f"head {RD_HEAD}\n\n**Verdict:** Approved.\n\nRe-reviewed after a push; head {OTHER_HEAD}."
    assert _rows(_rd5073_review(body=body)) == []


def test_a_declared_veto_on_an_approved_review_is_not_a_pass() -> None:
    """A later objection outranks an earlier approval line, exactly as before (#4885)."""
    body = f"head {RD_HEAD}\n\n**Verdict:** Approved.\n\n**Verdict:** FIX-NEEDED @{RD_HEAD}"
    assert _rows(_rd5073_review(body=body)) == []


def test_a_quoted_verdict_binds_nothing() -> None:
    quoted = "\n".join(f"> {line}" for line in GM6077_BODY.splitlines())
    assert _rows(_gm6077_review(body=quoted)) == []


def test_a_same_provider_approval_still_holds() -> None:
    """#5692: a Google bot's fresh-session PASS now clears a Google lane's head."""
    rows = _rows(_gm6077_review())
    assert independent_review_hold_reason(rows, head_sha=GM_HEAD, author_model="agy-desk-001") == []


def test_an_earlier_fleet_approval_does_not_outrank_a_later_veto() -> None:
    """The reviewer's own later objection still holds the head (#4778/#4782)."""
    reviews = [
        _gm6077_review(),
        _review(
            "CHANGES_REQUESTED",
            f"## Independent Exact-Head Acceptance Review (desk / `gemini`)\n\nFIX-NEEDED @{GM_HEAD}\n",
            GEMINI_BOT,
            "2026-12-09T14:30:00Z",
            sha=GM_HEAD,
        ),
    ]
    rows = _rows(*reviews)
    reasons = independent_review_hold_reason(rows, head_sha=GM_HEAD, author_model=AUTHOR_MODEL)
    assert reasons and reasons[0].startswith(f"independent exact-head review is FIX-NEEDED at {GM_HEAD}")
