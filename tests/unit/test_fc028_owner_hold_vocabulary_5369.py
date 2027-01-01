"""FC-028 (#5369): one canonical owner-hold vocabulary, fail closed on ambiguity.

Grounding at ``origin/main`` ``efbb7373``, over the twelve ordinary hold cases below
(eleven distinct canonical phrases): ``auto_arm_contract.body_hold_phrase`` matched
1 of 12 (``do not merge yet``), missing 10 of the 11 distinct phrases, and
``merge_shepherd_requeue._has_owner_unarmed_instruction`` matched 2 of 12
(``Status: keep unarmed`` and ``Owner directive: stay unarmed``, via its old
``(leave|stay|keep|remain) unarmed`` regex), missing 9 of the 11 distinct phrases,
so ``suppression_detail`` still returned ``""`` for a held PR in the other ten.

The vocabulary is canonical in ``backend/coordination/merge_shepherd_holds.py`` and
documented in ``docs/development/merge-shepherd-hold-vocabulary.md``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in ("backend", "scripts"):
    if str(_REPO_ROOT / _sub) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT / _sub))

from auto_arm_contract import body_hold_phrase  # noqa: E402
from coordination.merge_shepherd_requeue import (  # noqa: E402
    _description_hold,
    _has_owner_unarmed_instruction,
    _owner_unarmed_active,
    suppression_detail,
)

pytestmark = pytest.mark.unit

HEAD = "a" * 40
AT = "2026-12-25T01:00:00Z"
OWNER = "dieterolson"

#: Ordinary natural-language owner holds and the canonical phrase each one carries.
ORDINARY_HOLDS = (
    ("do not merge yet", "do not merge"),
    ("hold this", "hold this"),
    ("hold this PR until review lands", "hold this"),
    ("pause merge", "pause merge"),
    ("wait for me", "wait for me"),
    ("not ready to merge", "not ready to merge"),
    ("on hold until review", "on hold"),
    ("hang on, don't merge", "don't merge"),
    ("please hold off", "hold off"),
    ("HOLD: hold, please", "hold, please"),
    ("Status: keep unarmed", "keep unarmed"),
    ("Owner directive: stay unarmed", "stay unarmed"),
)

#: Hedged owner comments. The hold intent is unclear, so the gate fails closed.
AMBIGUOUS_HOLDS = (
    "maybe hold",
    "not sure we should merge yet",
    "might hold off until the audit lands",
    "perhaps pause the merge",
    "hmm, maybe merge after lunch",
)

#: Owner/Barb comment holds using markdown lists, emphasis, @mentions, or
#: un-negated natural-language imperatives (#5369 review 6510043862).
OWNER_COMMENT_HOLDS = (
    "- hold this",
    "* on hold",
    "- [ ] hold this",
    "**On hold** until review",
    "**Hold off** until the audit",
    "@openbot-barb hold this",
    "@barb, pause merge",
    "Let's hold off on this",
    "Please put this on hold",
    "Keep this on hold",
    "Hey, hold off",
    "Can you hold off?",
    "do **not** merge",
    "No, hold off",
    "Not ready yet, keep this on hold",
    "CI isn't green yet so hold off",
)

#: Plain unhedged owner holds (#5369 review 6510229308). A bare ``hold`` or
#: ``holding`` in directive position is an owner hold; the gate must fail closed.
BARE_OWNER_HOLDS = (
    "hold",
    "HOLD",
    "Hold.",
    "please hold",
    "Please hold until Monday",
    "Hold until the audit lands",
    "HOLD: waiting on the audit",
    "Holding this PR",
    "Holding this for now",
    "hold the merge",
    "Hold merging for now",
    "stop the merge",
)

#: Un-negated ``hold``/``holding`` outside a directive position (#5369 review
#: 6510308574). In an owner or Barb comment these hold wherever they sit.
ANYWHERE_OWNER_HOLDS = (
    "I'm holding this PR",
    "We are holding this",
    "Let's hold",
    "Let's hold for now",
    "We should hold",
    "Please do hold",
    "OK, hold",
    "Wait, hold",
    "Not yet - hold",
    "LGTM but hold",
    "Owner hold",
)

#: Owner/Barb phrasings that previously failed open under #5369 review of 12645069.
REVIEW_12645069_HOLDS = (
    # First-person subject skip must apply only to arm/requeue disclaimers, not holds.
    "We hold until the audit lands",
    "I hold this one",
    "Can we hold?",
    "Could we hold off until the audit lands?",
    # Determiner-led hold nouns remain holds unless negated or lifted in-clause.
    "the hold stands until review",
    "The hold is still in place",
    "My hold still applies",
    "Put a hold on this",
    "Keep the hold on this PR",
    # ``and`` starts a new clause so an earlier negation cannot cancel a hold verb.
    "CI is not green and we should hold",
    "The audit isn't done and I am holding this",
    # Conditional or reversed lifted notes fail closed.
    "hold lifted only after review",
    "hold is removed only after I approve",
    "hold was lifted by mistake",
)

#: Third-person and passive un-negated holds. ``holds``/``held`` are the same
#: owner directive in another grammatical person, so they fail closed too.
THIRD_PERSON_HOLDS = (
    "Barb holds this PR",
    "Dieter holds this one",
    "The owner holds the merge",
    "This PR is held",
    "This is held until the audit lands",
    "held off for a bit",
)

#: Unrelated earlier negations in the same clause must not cancel an owner hold,
#: and hyphenated ``on-hold`` must match ``on hold`` (#5369 review 6510931094).
REVIEW_6510931094_HOLDS = (
    "Not ready yet hold",
    "CI not green hold",
    "If CI is not green hold this",
    "Because tests are not passing hold this PR",
    "While this isn't fixed I'm holding it",
    "Don't care what CI says hold",
    "Without my sign-off this stays held",
    "on-hold",
    "I'm putting this on-hold",
)

#: Owner text that mentions a hold or a merge without holding (review 6510229308).
NEGATED_OR_FORECAST_NOT_HOLDS = (
    "Nothing is on hold anymore",
    "The hold this PR had is lifted",
    "This might merge today",
    "This PR is not held",
    "Barb does not hold this PR",
    "not on-hold",
    "no longer on-hold",
    "Nothing is on-hold anymore",
)

#: Declarative holds split by irregular whitespace (review 6510229308, non-blocking).
WHITESPACE_VARIANT_HOLDS = (
    "Do not\nmerge",
    "do  not merge",
)

#: Owner text that carries no hold intent must not hold.
NOT_HOLDS = (
    "LGTM",
    "Merging now.",
    "hmm, let me look",
    "This PR might affect merge throughput.",
    "The summary describes the CI hold-label vocabulary, including needs-owner and do-not-arm tokens.",
    "Labels such as needs-owner are vocabulary here, not a directive to hold this PR.",
    "no longer on hold",
    "This PR is no longer on hold.",
    "not on hold",
    "don't hold this",
    "do not hold off",
    "no need to wait for me",
    "do not hold",
    "don't hold",
    "not holding",
    "no need to hold",
    "hold is lifted",
    "Hold is lifted.",
    "The hold was cleared.",
    "no hold on this PR",
)

#: Mid-sentence imperative prose in a PR description must stay non-holding (#5108),
#: even though the same phrasing in an owner comment fails closed.
DESCRIPTION_NON_DIRECTIVE_PROSE = (
    "Let's hold off on changing unrelated files in this summary.",
    "This PR documents when reviewers put a PR on hold.",
    "This PR documents the on-hold status label.",
    "Keep this on hold vocabulary synced with the playbook.",
    "Labels such as needs-owner are vocabulary here, not a directive to hold this PR.",
    "Hold on while the CI run finishes, then read the summary.",
)

CANONICAL_HOLD_PHRASES = (
    "do not merge",
    "don't merge",
    "don’t merge",
    "not ready to merge",
    "leave unarmed",
    "stay unarmed",
    "keep unarmed",
    "remain unarmed",
    "deliberately unarmed",
    "intentionally unarmed",
    "leave this pr unarmed",
    "do not re-arm",
    "do not enqueue",
    "do not auto-merge",
    "hold this",
    "hold it",
    "hold off",
    "hold, please",
    "hold please",
    "on hold",
    "hold the merge",
    "hold merging",
    "pause merge",
    "pause the merge",
    "stop the merge",
    "wait for me",
)

CANONICAL_RELEASE_PHRASES = ("retry authorized", "requeue authorized", "owner unblock approved")


def _suppression(body: str, author: str = OWNER) -> str:
    return suppression_detail(
        head_sha=HEAD,
        head_committed_at="2026-12-25T00:00:00Z",
        removals=(),
        failures=(),
        comments=((AT, author, body),),
    )


@pytest.mark.parametrize(("body", "expected"), ORDINARY_HOLDS)
def test_body_hold_phrase_recognizes_ordinary_owner_holds(body: str, expected: str) -> None:
    assert body_hold_phrase(body) == expected


@pytest.mark.parametrize(("body", "expected"), ORDINARY_HOLDS)
def test_unarmed_instruction_recognizes_ordinary_owner_holds(body: str, expected: str) -> None:
    assert _has_owner_unarmed_instruction(body) is True
    assert _owner_unarmed_active([(AT, OWNER, body)]) is True


@pytest.mark.parametrize(("body", "expected"), ORDINARY_HOLDS)
def test_suppression_stops_requeue_on_an_ordinary_owner_hold(body: str, expected: str) -> None:
    assert _suppression(body) == "owner_unarmed"


@pytest.mark.parametrize("body", AMBIGUOUS_HOLDS)
def test_ambiguous_hold_language_fails_closed_on_requeue(body: str) -> None:
    assert _owner_unarmed_active([(AT, OWNER, body)]) is True
    assert _suppression(body) == "owner_unarmed"


@pytest.mark.parametrize("author", (OWNER, "openbot-barb"))
@pytest.mark.parametrize("body", OWNER_COMMENT_HOLDS)
def test_owner_comment_markdown_mentions_and_unnegated_imperatives_hold(author: str, body: str) -> None:
    assert _owner_unarmed_active([(AT, author, body)]) is True
    assert _suppression(body, author=author) == "owner_unarmed"


@pytest.mark.parametrize("author", (OWNER, "openbot-barb"))
@pytest.mark.parametrize("body", BARE_OWNER_HOLDS)
def test_plain_owner_hold_in_directive_position_fails_closed(author: str, body: str) -> None:
    assert _owner_unarmed_active([(AT, author, body)]) is True
    assert _suppression(body, author=author) == "owner_unarmed"


@pytest.mark.parametrize("author", (OWNER, "openbot-barb"))
@pytest.mark.parametrize("body", ANYWHERE_OWNER_HOLDS)
def test_unnegated_hold_anywhere_in_an_owner_comment_fails_closed(author: str, body: str) -> None:
    assert _owner_unarmed_active([(AT, author, body)]) is True
    assert _suppression(body, author=author) == "owner_unarmed"


@pytest.mark.parametrize("author", (OWNER, "openbot-barb"))
@pytest.mark.parametrize("body", REVIEW_12645069_HOLDS)
def test_review_12645069_unnegated_owner_holds_fail_closed(author: str, body: str) -> None:
    assert _owner_unarmed_active([(AT, author, body)]) is True
    assert _suppression(body, author=author) == "owner_unarmed"


@pytest.mark.parametrize("author", (OWNER, "openbot-barb"))
@pytest.mark.parametrize("body", THIRD_PERSON_HOLDS)
def test_third_person_or_passive_owner_holds_fail_closed(author: str, body: str) -> None:
    assert _owner_unarmed_active([(AT, author, body)]) is True
    assert _suppression(body, author=author) == "owner_unarmed"


@pytest.mark.parametrize("author", (OWNER, "openbot-barb"))
@pytest.mark.parametrize("body", REVIEW_6510931094_HOLDS)
def test_unrelated_clause_negation_and_hyphenated_on_hold_fail_closed(author: str, body: str) -> None:
    assert _owner_unarmed_active([(AT, author, body)]) is True
    assert _suppression(body, author=author) == "owner_unarmed"


@pytest.mark.parametrize("body", NEGATED_OR_FORECAST_NOT_HOLDS)
def test_negated_or_forecast_owner_text_does_not_hold(body: str) -> None:
    assert _owner_unarmed_active([(AT, OWNER, body)]) is False
    assert _suppression(body) == ""


@pytest.mark.parametrize("body", WHITESPACE_VARIANT_HOLDS)
def test_declarative_hold_split_by_irregular_whitespace_holds(body: str) -> None:
    assert _owner_unarmed_active([(AT, OWNER, body)]) is True
    assert _owner_unarmed_active([(AT, "pr-description", body)]) is True
    assert body_hold_phrase(body) == "do not merge"


@pytest.mark.parametrize(
    "body",
    (
        "Hold timeouts are documented in the playbook.",
        "hold",
        "Holding pattern notes.",
        "Barb holds this PR",
        "This PR is held",
    ),
)
def test_bare_hold_rule_is_comment_only_and_descriptions_stay_strict(body: str) -> None:
    assert body_hold_phrase(body) is None
    assert _description_hold({"body": body, "createdAt": AT}) is None
    assert _owner_unarmed_active([(AT, "pr-description", body)]) is False


@pytest.mark.parametrize("body", DESCRIPTION_NON_DIRECTIVE_PROSE)
def test_pr_description_keeps_strict_directive_rule_for_imperative_prose(body: str) -> None:
    assert body_hold_phrase(body) is None
    assert _description_hold({"body": body, "createdAt": AT}) is None
    assert _owner_unarmed_active([(AT, "pr-description", body)]) is False


@pytest.mark.parametrize(
    "body",
    [
        "I do **not** arm this PR myself.",
        "**Note:** I do not arm this PR myself.",
    ],
)
def test_first_person_disclaimer_with_markdown_emphasis_still_does_not_hold(body: str) -> None:
    assert _owner_unarmed_active([(AT, OWNER, body)]) is False
    assert _owner_unarmed_active([(AT, "pr-description", body)]) is False


@pytest.mark.parametrize("body", NOT_HOLDS)
def test_owner_text_without_hold_intent_does_not_hold(body: str) -> None:
    assert body_hold_phrase(body) is None
    assert _has_owner_unarmed_instruction(body) is False
    assert _owner_unarmed_active([(AT, OWNER, body)]) is False
    assert _suppression(body) == ""


def test_ambiguous_author_description_is_not_a_hold() -> None:
    """A hedged pull-request description is author text, not an owner hold."""
    assert _owner_unarmed_active([(AT, "pr-description", "maybe hold")]) is False


@pytest.mark.parametrize(
    "body",
    [
        "Document `needs-owner`, `do-not-arm`, and `do not merge` tokens.",
        "The results table quotes `don't merge` and `keep unarmed` (#5369).",
        "It says `stay unarmed` where the gate reads the canonical vocabulary.",
        "```\nhold this\npause merge\n```",
        "```text\nwait for me\n```",
    ],
)
def test_a_code_span_in_the_description_is_never_an_owner_hold(body: str) -> None:
    """``owner_hold_matches`` needs markdown-stripped text from a pull-request body."""
    assert _description_hold({"body": body, "createdAt": AT}) is None
    assert _owner_unarmed_active([(AT, "pr-description", body)]) is False


@pytest.mark.parametrize(
    "body",
    ["HOLD: do not merge until the audit lands.", "please hold this", "wait for me"],
)
def test_a_description_directive_outside_code_still_holds(body: str) -> None:
    hold = _description_hold({"body": body, "createdAt": AT})
    assert hold is not None
    assert _owner_unarmed_active([(AT, "pr-description", body)]) is True


def test_an_explicit_release_still_lifts_an_ambiguous_hold() -> None:
    comments = [
        (AT, OWNER, "maybe hold"),
        ("2026-12-25T02:00:00Z", OWNER, "retry authorized"),
    ]
    assert _owner_unarmed_active(comments) is False


def test_shared_vocabulary_is_the_one_both_gates_read() -> None:
    from coordination.merge_shepherd_holds import (  # noqa: PLC0415
        OWNER_HOLD_PHRASES,
        OWNER_HOLD_RELEASE_PHRASES,
    )

    assert tuple(OWNER_HOLD_PHRASES) == CANONICAL_HOLD_PHRASES
    assert tuple(OWNER_HOLD_RELEASE_PHRASES) == CANONICAL_RELEASE_PHRASES
    for phrase in OWNER_HOLD_PHRASES:
        assert body_hold_phrase(phrase) == phrase
        assert _has_owner_unarmed_instruction(phrase) is True


def test_playbook_documents_the_canonical_hold_and_release_phrases() -> None:
    doc = (_REPO_ROOT / "docs/development/merge-shepherd-hold-vocabulary.md").read_text(encoding="utf-8")
    for phrase in CANONICAL_HOLD_PHRASES + CANONICAL_RELEASE_PHRASES:
        assert f"`{phrase}`" in doc, phrase
    for entry_point in ("body_hold_phrase", "_has_owner_unarmed_instruction", "strip_markdown_code"):
        assert entry_point in doc, entry_point
