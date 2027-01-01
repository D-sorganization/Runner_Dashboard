"""FC-028 (#5669): four more ways of saying "leave this PR alone" hold it."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "backend"))

from auto_arm_contract import body_hold_phrase  # noqa: E402
from coordination.merge_shepherd_requeue import _has_owner_unarmed_instruction  # noqa: E402

pytestmark = pytest.mark.unit

PHRASES = ("leave this PR unarmed", "do not re-arm", "do not enqueue", "do not auto-merge")


@pytest.mark.parametrize("phrase", PHRASES)
def test_phrase_holds_in_description_and_owner_comment(phrase: str) -> None:
    text = f"Please {phrase} until the audit lands."
    assert body_hold_phrase(text)
    assert _has_owner_unarmed_instruction(text.lower())


@pytest.mark.parametrize("phrase", PHRASES)
@pytest.mark.parametrize("template", ["The `{}` phrase is documented.", "Vocabulary:\n```\n{}\n```\n"])
def test_code_mention_in_description_does_not_hold(phrase: str, template: str) -> None:
    assert not body_hold_phrase(template.format(phrase))


@pytest.mark.parametrize("phrase", PHRASES)
def test_phrase_is_published(phrase: str) -> None:
    doc = (_REPO_ROOT / "docs/development/merge-shepherd-hold-vocabulary.md").read_text(encoding="utf-8")
    assert f"- `{phrase.casefold()}`" in doc.casefold()
