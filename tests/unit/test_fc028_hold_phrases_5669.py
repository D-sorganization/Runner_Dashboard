"""FC-028 follow-up (#5669): four more PR hold phrases, code mentions still ignored.

Grounding at ``origin/main`` ``453aa58a``: ``body_hold_phrase`` and the requeue
gate recognized none of ``leave this PR unarmed``, ``do not re-arm``,
``do not enqueue`` or ``do not auto-merge``. They are added to the canonical
declarative vocabulary in ``backend/coordination/merge_shepherd_holds.py`` so
both gates read them, and the published vocabulary documents them.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in ("backend", "scripts"):
    if str(_REPO_ROOT / _sub) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT / _sub))

from auto_arm_contract import _HOLD_LABEL_TOKENS, body_hold_phrase  # noqa: E402
from coordination.merge_shepherd_holds import (  # noqa: E402
    OWNER_HOLD_DECLARATIVE_PHRASES,
    OWNER_HOLD_PHRASES,
    strip_markdown_code,
)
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

#: The four phrases named by #5669, canonical form, and ordinary prose carrying each.
NEW_HOLDS = (
    ("leave this pr unarmed", "leave this PR unarmed until the audit lands"),
    ("leave this pr unarmed", "Leave this PR unarmed."),
    ("do not re-arm", "do not re-arm this PR"),
    ("do not re-arm", "Please do not re-arm until review lands."),
    ("do not enqueue", "do not enqueue"),
    ("do not enqueue", "Do not enqueue until CI is green."),
    ("do not auto-merge", "do not auto-merge"),
    ("do not auto-merge", "Do not auto-merge this PR."),
)

#: Whitespace and inline-emphasis variants of the same four phrases.
VARIANT_HOLDS = (
    ("do not re-arm", "do  not re-arm"),
    ("do not re-arm", "do **not** re-arm"),
    ("do not enqueue", "Do not\nenqueue"),
    ("do not auto-merge", "do not\nauto-merge"),
    ("leave this pr unarmed", "leave this PR\nunarmed"),
)

#: Backticked and fenced mentions are documentation, not directives.
CODE_MENTIONS = (
    "Hold phrases: `leave this PR unarmed`, `do not re-arm`, `do not enqueue`, `do not auto-merge`.",
    "The gate reads `do not re-arm` and `do not enqueue` from the canonical list.",
    "```\nleave this PR unarmed\ndo not re-arm\ndo not enqueue\ndo not auto-merge\n```",
    "~~~text\ndo not auto-merge\n~~~",
)


def _suppression(body: str, author: str = OWNER) -> str:
    return suppression_detail(
        head_sha=HEAD,
        head_committed_at="2026-12-25T00:00:00Z",
        removals=(),
        failures=(),
        comments=((AT, author, body),),
    )


@pytest.mark.parametrize(("expected", "body"), NEW_HOLDS)
def test_body_hold_phrase_recognizes_the_new_owner_holds(expected: str, body: str) -> None:
    assert body_hold_phrase(body) == expected


@pytest.mark.parametrize(("expected", "body"), NEW_HOLDS)
def test_requeue_gate_recognizes_the_new_owner_holds(expected: str, body: str) -> None:
    assert _has_owner_unarmed_instruction(body) is True
    assert _owner_unarmed_active([(AT, OWNER, body)]) is True
    assert _suppression(body) == "owner_unarmed"


@pytest.mark.parametrize(("expected", "body"), NEW_HOLDS)
def test_pr_description_gate_recognizes_the_new_owner_holds(expected: str, body: str) -> None:
    hold = _description_hold({"body": body, "createdAt": AT})
    assert hold is not None and hold[2] == body
    assert body_hold_phrase(body) == expected
    assert _owner_unarmed_active([(AT, "pr-description", body)]) is True


@pytest.mark.parametrize(("expected", "body"), VARIANT_HOLDS)
def test_whitespace_and_emphasis_variants_hold(expected: str, body: str) -> None:
    assert body_hold_phrase(body) == expected
    assert _has_owner_unarmed_instruction(body) is True


@pytest.mark.parametrize("body", CODE_MENTIONS)
def test_backticked_and_fenced_mentions_of_the_new_phrases_are_ignored(body: str) -> None:
    assert body_hold_phrase(body) is None
    assert _description_hold({"body": body, "createdAt": AT}) is None
    assert _owner_unarmed_active([(AT, "pr-description", body)]) is False


def test_code_stripping_keeps_unpaired_backticks_fail_closed() -> None:
    assert strip_markdown_code("`unpaired do not re-arm") == "`unpaired do not re-arm"
    assert body_hold_phrase("`unpaired do not re-arm") == "do not re-arm"


def test_new_phrases_are_published_declarative_vocabulary() -> None:
    for phrase in ("leave this pr unarmed", "do not re-arm", "do not enqueue", "do not auto-merge"):
        assert phrase in OWNER_HOLD_PHRASES
        assert phrase in OWNER_HOLD_DECLARATIVE_PHRASES
        assert phrase == phrase.casefold() and phrase == phrase.strip()


def test_hold_label_tokens_are_single_hyphenated_tokens_only() -> None:
    """Hyphenated verb phrases are canonical phrases, never label tokens."""
    assert _HOLD_LABEL_TOKENS
    for token in _HOLD_LABEL_TOKENS:
        assert "-" in token and " " not in token, token


def test_playbook_publishes_the_new_phrases() -> None:
    doc = (_REPO_ROOT / "docs/development/merge-shepherd-hold-vocabulary.md").read_text(encoding="utf-8")
    for phrase in ("leave this pr unarmed", "do not re-arm", "do not enqueue", "do not auto-merge"):
        assert f"`{phrase}`" in doc, phrase
