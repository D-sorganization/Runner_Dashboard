"""FC-028 (#5369): one canonical owner-hold vocabulary, fail closed on ambiguity.

Grounding at ``origin/main`` ``efbb7373``: ``auto_arm_contract.body_hold_phrase``
matched only ``do not merge yet`` of the ordinary hold phrasings below (10 of 11
missed) and ``merge_shepherd_requeue._has_owner_unarmed_instruction`` matched none
of them (11 of 11 missed), so ``suppression_detail`` returned ``""`` for a held PR.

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

#: Owner text that carries no hold intent must not hold.
NOT_HOLDS = (
    "LGTM",
    "Merging now.",
    "hmm, let me look",
    "This PR might affect merge throughput.",
    "The summary describes the CI hold-label vocabulary, including needs-owner and do-not-arm tokens.",
    "Labels such as needs-owner are vocabulary here, not a directive to hold this PR.",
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
    "hold this",
    "hold it",
    "hold off",
    "hold, please",
    "hold please",
    "on hold",
    "pause merge",
    "pause the merge",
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


@pytest.mark.parametrize("body", NOT_HOLDS)
def test_owner_text_without_hold_intent_does_not_hold(body: str) -> None:
    assert body_hold_phrase(body) is None
    assert _has_owner_unarmed_instruction(body) is False
    assert _owner_unarmed_active([(AT, OWNER, body)]) is False
    assert _suppression(body) == ""


def test_ambiguous_author_description_is_not_a_hold() -> None:
    """A hedged pull-request description is author text, not an owner hold."""
    assert _owner_unarmed_active([(AT, "pr-description", "maybe hold")]) is False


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
    for entry_point in ("body_hold_phrase", "_has_owner_unarmed_instruction"):
        assert entry_point in doc, entry_point
