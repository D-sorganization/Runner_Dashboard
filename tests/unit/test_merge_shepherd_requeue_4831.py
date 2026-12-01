"""Offline replay: stale manual_dequeue must not block re-arm when a newer
independent exact-head PASS review supersedes it.

Regression test for RD#4831 (observed: run 46660014653, 2026-11-20 13:39Z removed
from queue; independent approve review recorded at 13:54Z; shepherd stalled).
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in ("backend",):
    if str(_REPO_ROOT / _sub) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT / _sub))

from coordination.merge_shepherd_requeue import suppression_detail  # noqa: E402

_HEAD_SHA = "aabbccdd1122334455667788990011223344556677"  # pragma: allowlist secret
_HEAD_AT = "2026-11-20T13:00:00Z"
_DEQUEUE_AT = "2026-11-20T13:39:00Z"
_REVIEW_AT = "2026-11-20T13:54:00Z"


def _removals(ts: str, reason: str = "manual_dequeue") -> list[tuple[str, str]]:
    return [(ts, reason)]


def test_manual_dequeue_superseded_by_later_independent_pass_no_suppression() -> None:
    """Core regression: newer independent approve review clears the stale hold."""
    result = suppression_detail(
        head_sha=_HEAD_SHA,
        head_committed_at=_HEAD_AT,
        removals=_removals(_DEQUEUE_AT),
        failures=[],
        comments=[],
        independent_pass_reviews=[(_REVIEW_AT, _HEAD_SHA)],
    )
    assert result == "", f"expected no suppression, got {result!r}"


def test_manual_dequeue_no_review_still_suppressed() -> None:
    """Without a newer review, manual dequeue still blocks re-arm."""
    result = suppression_detail(
        head_sha=_HEAD_SHA,
        head_committed_at=_HEAD_AT,
        removals=_removals(_DEQUEUE_AT),
        failures=[],
        comments=[],
        independent_pass_reviews=[],
    )
    assert result == "manual_dequeue", f"expected manual_dequeue suppression, got {result!r}"


def test_manual_dequeue_review_wrong_sha_still_suppressed() -> None:
    """A review for a different SHA does not clear the hold."""
    different_sha = "deadbeef" * 5
    result = suppression_detail(
        head_sha=_HEAD_SHA,
        head_committed_at=_HEAD_AT,
        removals=_removals(_DEQUEUE_AT),
        failures=[],
        comments=[],
        independent_pass_reviews=[(_REVIEW_AT, different_sha)],
    )
    assert result == "manual_dequeue", f"expected manual_dequeue suppression, got {result!r}"


def test_manual_dequeue_review_before_dequeue_still_suppressed() -> None:
    """A review recorded BEFORE the dequeue timestamp does not supersede the hold."""
    review_before_dequeue = "2026-11-20T13:30:00Z"
    result = suppression_detail(
        head_sha=_HEAD_SHA,
        head_committed_at=_HEAD_AT,
        removals=_removals(_DEQUEUE_AT),
        failures=[],
        comments=[],
        independent_pass_reviews=[(review_before_dequeue, _HEAD_SHA)],
    )
    assert result == "manual_dequeue", f"expected manual_dequeue suppression, got {result!r}"


def test_no_manual_dequeue_pass_reviews_ignored() -> None:
    """When there is no manual dequeue, independent pass reviews are irrelevant."""
    result = suppression_detail(
        head_sha=_HEAD_SHA,
        head_committed_at=_HEAD_AT,
        removals=[],
        failures=[],
        comments=[],
        independent_pass_reviews=[(_REVIEW_AT, _HEAD_SHA)],
    )
    assert result == "", f"expected no suppression, got {result!r}"


def test_dequeue_before_head_ignored_even_without_review() -> None:
    """A removal that pre-dates the head commit is irrelevant."""
    before_head = "2026-11-20T12:50:00Z"
    result = suppression_detail(
        head_sha=_HEAD_SHA,
        head_committed_at=_HEAD_AT,
        removals=_removals(before_head),
        failures=[],
        comments=[],
        independent_pass_reviews=[],
    )
    assert result == "", f"expected no suppression, got {result!r}"
