"""RD#5072: first-person author handoffs are not owner-unarmed holds.

Regression for Gasification_Model#6077. A standard PR-description handoff line
such as ``"Next step: independent review; I do not arm or merge this PR myself."``
matched ``\\bdo not arm\\b`` inside :data:`_OWNER_UNARMED` and made the merge
shepherd dequeue and disarm the PR with ``Reason: merge shepherd
(owner_unarmed)``. A first-person statement about the author's own behaviour is
not an imperative owner instruction, so it must not set the hold.

The imperative forms (``do not arm``, ``do not requeue``, ``leave unarmed``,
``keep unarmed``, ``stay unarmed``, ``remain unarmed``) must keep holding.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from coordination.merge_shepherd_requeue import _owner_unarmed_active

_STAMP = "2026-12-09T12:40:26Z"
# The sentinel author merge_shepherd uses for the pull-request description.
_PR_DESCRIPTION = "pr-description"
# An exact owner login, so the comment path is also exercised.
_OWNER = "dieterolson"

_FIRST_PERSON_HANDOFFS = (
    "Next step: independent review; I do not arm or merge this PR myself.",
    "I do not requeue this PR myself.",
    "I don't arm PRs.",
    "We do not arm this PR; a reviewer must approve it.",
    "i do not arm this pr.",
)

_IMPERATIVE_HOLDS = (
    "do not arm",
    "Do not requeue this head.",
    "leave unarmed",
    "keep unarmed",
    "stay unarmed",
    "remain unarmed",
    "Owner directive: do not arm this PR.",
    "Please do not arm until the assessment board clears it.",
)


@pytest.mark.unit
@pytest.mark.parametrize("body", _FIRST_PERSON_HANDOFFS)
def test_first_person_handoff_in_description_is_not_owner_unarmed(body: str) -> None:
    """An author describing their own restraint does not set an owner hold."""
    assert _owner_unarmed_active([(_STAMP, _PR_DESCRIPTION, body)]) is False


@pytest.mark.unit
@pytest.mark.parametrize("body", _IMPERATIVE_HOLDS)
def test_imperative_hold_in_description_still_blocks(body: str) -> None:
    """Imperative instructions keep setting the hold."""
    assert _owner_unarmed_active([(_STAMP, _PR_DESCRIPTION, body)]) is True


@pytest.mark.unit
def test_first_person_handoff_from_owner_login_is_not_owner_unarmed() -> None:
    """The first-person exclusion also applies to authorised comment authors."""
    body = "I do not arm or merge this PR myself."
    assert _owner_unarmed_active([(_STAMP, _OWNER, body)]) is False


@pytest.mark.unit
def test_imperative_hold_from_owner_login_still_blocks() -> None:
    """An imperative owner comment is unchanged."""
    assert _owner_unarmed_active([(_STAMP, _OWNER, "do not requeue this head")]) is True
