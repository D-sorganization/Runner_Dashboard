"""#5332: a provider-qualified reviewer model id (``agy/gemini-4-neon-high``) binds.

RM#3307 was ejected from the merge queue twice because the shared Signal 5 parser read
``reviewer_model=""`` from a heading that signs the fleet's published form,

    ### Independent Exact-Head Acceptance Review (`agy-lane-3833` / `agy/gemini-4-neon-high`)

so ``verdict_is_independent`` fell back to the App-login family and the fallback needed both
sides to resolve one; the author's ``Model: qwen3.8-flash`` trailer names a lane, not a provider.
The sibling readers (``backend/staff/independent_exact_head_verdict.py``,
``backend/coordination/merge_shepherd_exact_head.py``) already accept a backticked slash token.

The slash is only read inside backticks, so the ambiguity rules RD hardened in #4884 still fail
closed: the lane id before the separator may never contain one, and an unquoted token may not
either (#5332 acceptance 4).
"""

from __future__ import annotations

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared_scripts import independent_exact_head_review

pytestmark = pytest.mark.unit

MARKER = independent_exact_head_review.INDEPENDENT_REVIEW_MARKER

GEMINI_BOT = "d-sorggeminiagent[bot]"
HUB_BOT = "d-sorg-runner-dashboard[bot]"
HUMAN_LOGIN = "dieterolson"

#: The queued head on ``D-sorganization/Repository_Management`` PR 3307.
RM_HEAD = "db94b64f760dbe902224c9d38729b02f02a0046b"  # pragma: allowlist secret
STALE_HEAD = "b" * 40

QUALIFIED_MODEL = "agy/gemini-4-neon-high"
QUALIFIED_HEADING = f"(`agy-lane-3833` / `{QUALIFIED_MODEL}`)"
#: The author's trailer on that PR names a lane slug, not a provider family.
LANE_AUTHOR_MODEL = "qwen3.8-flash"


@pytest.fixture(params=["shared", "synced"])
def reader(request: pytest.FixtureRequest) -> SimpleNamespace:
    """The shared parser and its vendored deploy mirror, so both grammars are pinned."""
    if request.param == "shared":
        return SimpleNamespace(**vars(independent_exact_head_review))
    path = Path(__file__).resolve().parents[2] / "vendor/rm-sync-4315/shared_scripts/independent_exact_head_review.py"
    return SimpleNamespace(**runpy.run_path(str(path)))


@pytest.fixture
def live_reader() -> SimpleNamespace:
    """Only the live shared module carries the publisher trust gate (#4323)."""
    return SimpleNamespace(**vars(independent_exact_head_review))


def _body(heading: str, *, verdict: str = "PASS", sha: str = RM_HEAD) -> str:
    return f"### {MARKER} {heading}\n{verdict} @{sha}\n"


def _comment(login: str, body: str, at: str = "2026-12-23T04:00:00Z") -> dict[str, object]:
    return {"body": body, "created_at": at, "user": {"login": login}}


def _review(login: str, body: str, *, commit_id: str = RM_HEAD, state: str = "APPROVED") -> dict[str, object]:
    return {
        "state": state,
        "body": body,
        "commit_id": commit_id,
        "submitted_at": "2026-12-23T04:00:00Z",
        "user": {"login": login},
        "id": 6491594351,
    }


# ------------------------------------------- acceptance 1: both readers see the token


def test_comment_heading_reads_the_qualified_model(reader: SimpleNamespace) -> None:
    row = reader.parse_independent_review_comment(_body(QUALIFIED_HEADING), reviewer_login=GEMINI_BOT)
    assert row is not None
    assert (row.verdict, row.reviewer_model, row.head_sha) == ("PASS", QUALIFIED_MODEL, RM_HEAD)


def test_approved_review_reads_the_qualified_model(reader: SimpleNamespace) -> None:
    rows = reader.parse_github_reviews([_review(GEMINI_BOT, _body(QUALIFIED_HEADING))])
    assert [(row.verdict, row.reviewer_model) for row in rows] == [("PASS", QUALIFIED_MODEL)]


def test_qualified_model_is_only_normalised_not_rewritten(reader: SimpleNamespace) -> None:
    """The token keeps its provider prefix; independence compares the bare id (#4249)."""
    row = reader.parse_independent_review_comment(
        _body(f"(`agy-lane-3833` / `{QUALIFIED_MODEL.upper()}`)"), reviewer_login=GEMINI_BOT
    )
    assert row is not None
    assert row.reviewer_model.lower() == QUALIFIED_MODEL


# --------------------------------- acceptance 2: the PASS clears the Signal 5 gate


def test_qualified_cross_family_pass_clears_the_gate(reader: SimpleNamespace) -> None:
    rows = reader.parse_issue_comments([_comment(GEMINI_BOT, _body(QUALIFIED_HEADING))])
    assert reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model=LANE_AUTHOR_MODEL) == []


def test_qualified_approved_review_clears_the_gate(reader: SimpleNamespace) -> None:
    rows = reader.parse_github_reviews([_review(GEMINI_BOT, _body(QUALIFIED_HEADING))])
    assert reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model=LANE_AUTHOR_MODEL) == []


def test_same_qualified_model_on_both_sides_still_holds(reader: SimpleNamespace) -> None:
    """Shared reader (#5692): same-model PASS counts; vendored snapshot still holds."""
    rows = reader.parse_issue_comments([_comment(GEMINI_BOT, _body(QUALIFIED_HEADING))])
    reasons = reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model=QUALIFIED_MODEL)
    if "vendor" in str(getattr(reader, "__file__", "")):
        assert reasons
    else:
        assert reasons == []


# --------------------------------------------- acceptance 3: refusals are unchanged


def test_qualified_pass_at_a_stale_head_still_holds(reader: SimpleNamespace) -> None:
    rows = reader.parse_issue_comments([_comment(GEMINI_BOT, _body(QUALIFIED_HEADING, sha=STALE_HEAD))])
    assert any(
        "no independent exact-head verdict" in reason
        for reason in reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model=LANE_AUTHOR_MODEL)
    )


def test_qualified_pass_from_an_untrusted_login_still_holds(live_reader: SimpleNamespace) -> None:
    rows = live_reader.parse_issue_comments([_comment(HUMAN_LOGIN, _body(QUALIFIED_HEADING))])
    assert live_reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model=LANE_AUTHOR_MODEL)


def test_hub_relay_names_no_reviewer_when_it_publishes_no_model(live_reader: SimpleNamespace) -> None:
    """The hub republishes another provider's verdict, so a token-free heading binds nothing."""
    rows = live_reader.parse_issue_comments([_comment(HUB_BOT, _body("(agy-lane-3833 / Gemini 4 Neon High)"))])
    assert [row.reviewer_model for row in rows] == [""]
    assert live_reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model=LANE_AUTHOR_MODEL)


def test_unreadable_spaced_display_name_from_the_author_family_still_holds(reader: SimpleNamespace) -> None:
    """No resolvable token plus a same-provider login is not independence (#4884)."""
    rows = reader.parse_issue_comments([_comment(GEMINI_BOT, _body("(agy-lane-3833 / Gemini 4 Neon High)"))])
    assert [row.reviewer_model for row in rows] == [""]
    assert reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model="gemini-3-pro")


# -------------------------------------- acceptance 4: ambiguous headings fail closed


@pytest.mark.parametrize(
    "heading",
    [
        "(a / b / c)",
        "(a / `b` extra)",
        "(a / b/c)",
        "(a / `agy/gemini/x`)",
        "(a / `agy/gemini-4-neon-high` extra)",
        "(a / agy/gemini-4-neon-high)",
    ],
)
def test_ambiguous_qualified_headings_yield_no_model(reader: SimpleNamespace, heading: str) -> None:
    row = reader.parse_independent_review_comment(_body(heading), reviewer_login=GEMINI_BOT)
    assert row is not None
    assert row.reviewer_model == ""
    assert reader.independent_review_hold_reason([row], head_sha=RM_HEAD, author_model=LANE_AUTHOR_MODEL)


# --------------------------- PR 5334 review: bare-id equivalence (#5332 follow-up)
#
# A provider prefix must not disguise the author's own model. The hub relay has no
# provider family, so only the model-string axis can refuse these PASSes.


@pytest.mark.parametrize(
    ("author_model", "reviewer_model"),
    [
        ("gemini-4-neon-high", "agy/gemini-4-neon-high"),
        ("agy/gemini-4-neon-high", "gemini-4-neon-high"),
        ("claude-opus-5-5", "anthropic/claude-opus-5-5"),
        ("anthropic/claude-opus-5-5", "claude-opus-5-5"),
        ("qwen3.8-flash", "qwen/qwen3.8-flash"),
        ("AGY/Gemini-4-Neon-High", "gemini-4-neon-high"),
    ],
)
def test_same_bare_model_with_provider_prefix_is_not_independent(
    reader: SimpleNamespace, author_model: str, reviewer_model: str
) -> None:
    assert reader.models_are_independent(author_model, reviewer_model) is False
    rows = reader.parse_issue_comments([_comment(HUB_BOT, _body(f"(seat-1 / `{reviewer_model}`)"))])
    # models_are_independent still compares bare ids; only the shared merge
    # guard (#5692) stopped refusing a same-model PASS.
    reasons = reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model=author_model)
    if "vendor" in str(getattr(reader, "__file__", "")):
        assert reasons
    else:
        assert reasons == []


@pytest.mark.parametrize(
    ("author_model", "reviewer_model"),
    [
        ("qwen3.8-flash", "agy/gemini-4-neon-high"),
        ("agy/gemini-4-neon-high", "qwen3.8-flash"),
        ("claude-opus-5-5", "gemini-4-neon-high"),
    ],
)
def test_different_bare_models_with_prefix_stay_independent(
    reader: SimpleNamespace, author_model: str, reviewer_model: str
) -> None:
    assert reader.models_are_independent(author_model, reviewer_model) is True
    rows = reader.parse_issue_comments([_comment(HUB_BOT, _body(f"(seat-1 / `{reviewer_model}`)"))])
    assert reader.independent_review_hold_reason(rows, head_sha=RM_HEAD, author_model=author_model) == []


@pytest.mark.parametrize("reviewer_model", ["", "agy/", "/"])
def test_empty_bare_model_is_not_independent(reader: SimpleNamespace, reviewer_model: str) -> None:
    assert reader.models_are_independent("gemini-4-neon-high", reviewer_model) is False
    assert reader.models_are_independent(reviewer_model, "gemini-4-neon-high") is False
