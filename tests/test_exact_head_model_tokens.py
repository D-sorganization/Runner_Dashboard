"""Reviewer identity parsing must accept plain tokens without granting spoofed PASS."""

from __future__ import annotations

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared_scripts import independent_exact_head_review

HEAD = "a" * 40
MARKER = independent_exact_head_review.INDEPENDENT_REVIEW_MARKER


@pytest.fixture(params=["shared", "synced"])
def reader(request: pytest.FixtureRequest) -> SimpleNamespace:
    if request.param == "shared":
        return SimpleNamespace(**vars(independent_exact_head_review))
    path = Path(__file__).resolve().parents[1] / "vendor/rm-sync-4315/shared_scripts/independent_exact_head_review.py"
    return SimpleNamespace(**runpy.run_path(str(path)))


def _review(reader: SimpleNamespace, heading: str) -> SimpleNamespace:
    review = reader.parse_independent_review_comment(f"### {MARKER} {heading}\nPASS @{HEAD}")
    assert review is not None
    return review


@pytest.mark.parametrize("seat,model", [("antigravity", "gemini"), ("codex", "gpt-6.1-sol")])
@pytest.mark.parametrize("quote", ["", "`"])
def test_model_token_allows_independent_pass(reader: SimpleNamespace, seat: str, model: str, quote: str) -> None:
    review = _review(reader, f"({seat} / {quote}{model}{quote})")
    assert review.reviewer_model == model
    assert reader.independent_review_hold_reason([review], head_sha=HEAD, author_model="claude-opus-5-5") == []


@pytest.mark.parametrize("seat,model", [("antigravity", "gemini"), ("codex", "gpt-6.1-sol")])
def test_plain_model_cannot_self_approve(reader: SimpleNamespace, seat: str, model: str) -> None:
    review = _review(reader, f"({seat} / {model.upper()})")
    assert review.reviewer_model == model.upper()
    assert reader.independent_review_hold_reason([review], head_sha=HEAD, author_model=f" {model} ")


@pytest.mark.parametrize(
    "heading",
    [
        "(antigravity / gemini / gpt-6.1-sol)",
        "(antigravity / gemini gpt-6.1-sol)",
        "(antigravity / `gemini` / gpt-6.1-sol)",
        "(antigravity / `gemini` extra)",
        "(antigravity / `gemini)",
        "(antigravity / gemini`)",
        "(antigravity / gemini",
        "(antigravity / )\nModel: gemini",
        "(antigravity /\ngemini)",
        f"(antigravity / `gemini`)\n### {MARKER} (codex / `gpt-6.1-sol`)",
        f"(antigravity / `gemini`)\n### {MARKER} (codex / )",
        f"(antigravity / `gemini`)\n### {MARKER.lower()} (codex / `gpt-6.1-sol`)",
    ],
)
def test_ambiguous_or_malformed_model_fails_closed(reader: SimpleNamespace, heading: str) -> None:
    review = _review(reader, heading)
    assert review.reviewer_model == ""
    assert reader.independent_review_hold_reason([review], head_sha=HEAD, author_model="gemini")


def test_plain_model_preserves_unknown_author_and_stale_head_holds(reader: SimpleNamespace) -> None:
    review = _review(reader, "(antigravity / gemini)")
    assert reader.independent_review_hold_reason([review], head_sha=HEAD, author_model="")
    assert reader.independent_review_hold_reason([review], head_sha="b" * 40, author_model="claude")
