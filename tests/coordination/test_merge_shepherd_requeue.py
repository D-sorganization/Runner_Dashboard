"""Regression tests for first-person author handoffs mistaken for owner holds (#5072)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in ("backend", "scripts"):
    if str(_REPO_ROOT / _sub) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT / _sub))

from coordination.merge_shepherd_requeue import _owner_unarmed_active  # noqa: E402

_AT = "2026-12-09T12:40:26Z"
_AUTHORS = ("dieterolson", "pr-description")


@pytest.mark.parametrize(
    "body",
    [
        "Next step: independent review; I do not arm or merge this PR myself.",
        "I do not requeue this PR myself.",
        "I don't arm PRs.",
        "I do not arm this PR.",
        "We do not arm PRs.",
        "I personally do not requeue this PR.",
    ],
)
@pytest.mark.parametrize("author", _AUTHORS)
def test_first_person_author_handoff_is_not_an_owner_hold(author: str, body: str) -> None:
    assert _owner_unarmed_active([(_AT, author, body)]) is False


@pytest.mark.parametrize(
    "body",
    [
        "do not arm",
        "Do not requeue this PR.",
        "Don't arm this PR.",
        "leave unarmed",
        "keep unarmed",
        "stay unarmed",
        "remain unarmed",
        "Please leave unarmed until review lands.",
        "Owner directive: do not arm this PR.",
        "Please do not arm until the assessment board clears it.",
    ],
)
@pytest.mark.parametrize("author", _AUTHORS)
def test_imperative_owner_hold_still_triggers(author: str, body: str) -> None:
    assert _owner_unarmed_active([(_AT, author, body)]) is True


def test_imperative_after_a_first_person_disclaimer_still_holds() -> None:
    body = "I do not arm this PR myself; do not requeue it."
    assert _owner_unarmed_active([(_AT, "dieterolson", body)]) is True


def test_technical_prose_about_holding_no_key_is_not_an_owner_hold() -> None:
    body = "The browser holds no key by design."
    assert _owner_unarmed_active([(_AT, "dieterolson", body)]) is False
