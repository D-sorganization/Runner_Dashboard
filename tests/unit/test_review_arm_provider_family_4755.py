"""PROVIDER_FAMILY must include qwen so review-arm can dispatch independent reviews (#4755)."""

from __future__ import annotations

import pytest
from staff.review import PROVIDER_FAMILY
from staff.review_arm.policy import Candidate, Decision, decide

_HEAD = "a" * 40


@pytest.mark.unit
def test_qwen_in_provider_family() -> None:
    """qwen must map to a provider family so the arm policy can dispatch a reviewer."""
    assert "qwen" in PROVIDER_FAMILY, (
        "qwen is not in PROVIDER_FAMILY; add 'qwen': 'alibaba' to backend/staff/review.py"
    )
    assert PROVIDER_FAMILY["qwen"] == "alibaba"


@pytest.mark.unit
def test_qwen_authored_pr_dispatches_independent_reviewer() -> None:
    """A qwen-authored PR must get a Decision('review', ...) not an escalate('unknown_author')."""
    c = Candidate(
        repo="Runner_Dashboard",
        pr=4751,
        head_sha=_HEAD,
        author_provider="qwen",
        checks_green=True,
        checks_head=_HEAD,
        holds_available=True,
        held=False,
        mergeable="MERGEABLE",
        merge_state="CLEAN",
        approved=False,
        queued=False,
        reviewed=False,
        prior_runs=0,
    )
    d = decide(c)
    assert d.action == "review", f"Expected action='review' but got {d!r}"
    assert d.reason == "independent_reviewer"
    assert d.provider in {"codex", "claude"}


@pytest.mark.unit
def test_qwen_authored_pr_does_not_escalate_unknown_author() -> None:
    """Before the fix, decide() returned Decision('escalate', 'unknown_author') for qwen."""
    c = Candidate(
        repo="Runner_Dashboard",
        pr=4751,
        head_sha=_HEAD,
        author_provider="qwen",
        checks_green=True,
        checks_head=_HEAD,
        holds_available=True,
        held=False,
        mergeable="MERGEABLE",
        merge_state="CLEAN",
        approved=False,
        queued=False,
        reviewed=False,
        prior_runs=0,
    )
    d = decide(c)
    assert not (d.action == "escalate" and d.reason == "unknown_author"), (
        "decide() escalated with unknown_author — 'qwen' is missing from PROVIDER_FAMILY"
    )
