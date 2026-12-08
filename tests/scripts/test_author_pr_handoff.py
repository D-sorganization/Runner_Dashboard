"""Author pull-request handoff must ask for review, not a self-hold (issue 4931)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "author_pr_handoff.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("author_pr_handoff", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
def test_handoff_asks_for_independent_review() -> None:
    mod = _load()
    text = mod.author_handoff_line()
    assert text == "Next step: independent exact-head review"
    assert "do not arm" not in text.lower()


@pytest.mark.unit
def test_author_boilerplate_is_not_an_owner_hold() -> None:
    mod = _load()
    samples = [
        "Next step: let CI and the merge queue run. Do not arm this head.",
        "No human reviewers requested. Do not arm auto-merge.",
        "Next step: independent exact-head review from a different model. Do not arm.",
        "Do not arm (this head).",
        "This pull request is not armed.",
    ]
    for sample in samples:
        assert mod.owner_hold_phrase(sample) is None, sample


@pytest.mark.unit
def test_real_owner_phrases_still_hold() -> None:
    mod = _load()
    assert mod.owner_hold_phrase("This change is deliberately unarmed.") == "deliberately unarmed"
    assert mod.owner_hold_phrase("Do not merge until the owner rules.") == "do not merge"
    assert mod.owner_hold_phrase("Leave unarmed.") == "leave unarmed"
    assert mod.owner_hold_phrase("Intentionally unarmed pending Dieter.") == "intentionally unarmed"
    assert mod.owner_hold_phrase("needs-owner sign-off") == "needs-owner"


@pytest.mark.unit
def test_backticked_and_fenced_mentions_are_not_owner_holds() -> None:
    mod = _load()
    samples = [
        "Enforce written holds (`HOLD:`, `DO-NOT-MERGE:`, `NEEDS-OWNER:`, `Blocked:`, etc.) in PR bodies.",
        "Document `needs-owner`, `do-not-arm`, and `do not merge` tokens.",
        "```markdown\nNEEDS-OWNER: example hold directive\ndeliberately unarmed\n```",
        "~~~\nneeds-owner\n~~~",
    ]
    for sample in samples:
        assert mod.owner_hold_phrase(sample) is None, sample


@pytest.mark.unit
def test_unclosed_backtick_and_prose_directives_fail_closed() -> None:
    mod = _load()
    assert mod.owner_hold_phrase("`unclosed backtick needs-owner") == "needs-owner"
    assert mod.owner_hold_phrase("NEEDS-OWNER: requires owner sign-off") == "needs-owner"
    assert mod.owner_hold_phrase("Please do-not-arm until Dieter checks.") == "do-not-arm"
