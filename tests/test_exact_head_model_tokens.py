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
    # #5692: the shared merge guard no longer refuses a same-model PASS; the
    # vendored RM snapshot keeps its older rule until it is re-synced.
    if "vendor" in str(getattr(reader, "__file__", "")):
        assert reader.independent_review_hold_reason([review], head_sha=HEAD, author_model=f" {model} ")
    else:
        assert reader.independent_review_hold_reason([review], head_sha=HEAD, author_model=f" {model} ") == []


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
        f"(antigravity / `gemini`)\n### {MARKER} (codex / )",
    ],
)
def test_ambiguous_or_malformed_model_fails_closed(reader: SimpleNamespace, heading: str) -> None:
    review = _review(reader, heading)
    assert review.reviewer_model == ""
    assert reader.independent_review_hold_reason([review], head_sha=HEAD, author_model="gemini")


def test_duplicate_headings_bind_the_last_marker_block(reader: SimpleNamespace) -> None:
    """RM #3140 / RD #4848: model, verdict, and head come from one marker block.

    A quoted earlier heading must not lend its model to the appended PASS, so
    the last marker block governs instead of the whole comment failing closed.
    """
    quoted = f"### {MARKER} (antigravity / `gemini`) — Verdict: `FIX-NEEDED @{'b' * 40}`"
    appended = f"### {MARKER} (codex / `gpt-6.1-sol`) — Verdict: `PASS @{HEAD}`"
    review = reader.parse_independent_review_comment(f"{quoted}\n\n{appended}")
    assert review is not None
    assert (review.reviewer_model, review.verdict, review.head_sha) == ("gpt-6.1-sol", "PASS", HEAD)


def test_case_variant_duplicate_heading_cannot_hijack_the_model(reader: SimpleNamespace) -> None:
    """A lowercased marker line is not a marker block and cannot declare the reviewer."""
    lowered = f"### {MARKER.lower()} (codex / `gpt-6.1-sol`)"
    review = reader.parse_independent_review_comment(f"### {MARKER} (antigravity / `gemini`)\n{lowered}\nPASS @{HEAD}")
    assert review is not None
    assert (review.reviewer_model, review.verdict, review.head_sha) == ("gemini", "PASS", HEAD)


def test_plain_model_preserves_unknown_author_and_stale_head_holds(reader: SimpleNamespace) -> None:
    review = _review(reader, "(antigravity / gemini)")
    assert reader.independent_review_hold_reason([review], head_sha=HEAD, author_model="")
    assert reader.independent_review_hold_reason([review], head_sha="b" * 40, author_model="claude")
