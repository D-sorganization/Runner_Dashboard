"""WP7: exact-head N=2 model-family quorum review gate (#5043).

A single independent approve proves one other vendor read the head. The quorum gate
asks for approvals from ``quorum`` *distinct* model families at the exact head, none of
them the author's family, so two models from one vendor (``gpt-6.1-sol`` and
``gpt-6-luna``) are one vote, not two.

Family provenance is the reviewer's provider (run store) or its authenticated fleet App
login (comment/review surfaces). A row that names neither, or names the shared fleet App,
cannot be attributed to a vendor and never counts (fail closed).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from coordination.merge_shepherd_exact_head import (
    DEFAULT_REVIEW_PASS_TTL_HOURS,
    HeadReviewPass,
    _login_provider,
    _parse_recorded_at,
    _provider_family,
    governing_pass_at_head,
    head_sha_matches,
)

DEFAULT_FAMILY_QUORUM = 2

#: The shared fleet App pushes for several CLI lanes, so it names no single vendor.
_UNATTRIBUTABLE_FAMILIES = frozenset({"", "fleet"})


def reviewer_family(row: HeadReviewPass) -> str:
    """Vendor family of the reviewer behind ``row``; ``""`` when it cannot be attributed."""
    family = _provider_family(row.reviewer_provider or _login_provider(row.reviewer_login))
    return "" if family in _UNATTRIBUTABLE_FAMILIES else family


def _fresh(row: HeadReviewPass, now: datetime, ttl_hours: int) -> bool:
    recorded = _parse_recorded_at(row.recorded_at)
    return recorded is not None and now - recorded <= timedelta(hours=max(1, ttl_hours))


def family_quorum_at_head(
    passes: Sequence[HeadReviewPass],
    *,
    pr: int,
    head_sha: str,
    author_provider: str,
    quorum: int = DEFAULT_FAMILY_QUORUM,
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
) -> tuple[bool, str]:
    """Whether ``quorum`` distinct non-author families approved ``head_sha`` and none vetoed it.

    Pre: ``quorum >= 2`` (one family is the existing single-pass gate) and ``head_sha`` is
    non-blank; violations raise ``ValueError``.
    Post: ``(True, "family_quorum_met:<families>")`` only when no reject binds the head (same
    rule as :func:`governing_pass_at_head`) and at least ``quorum`` fresh approves at this
    exact head come from distinct attributable families other than the author's. Otherwise
    ``False`` with ``unknown_author_family``, ``rejected_at_head`` or
    ``family_quorum_short:<have>/<need>``.
    """
    if quorum < 2:
        raise ValueError(f"quorum must be >= 2, got {quorum}")
    if not head_sha.strip():
        raise ValueError("head_sha must be non-blank")
    author_family = _provider_family(author_provider)
    if author_family in _UNATTRIBUTABLE_FAMILIES:
        return False, "unknown_author_family"
    clock = now if now is not None else datetime.now(tz=UTC)
    _, detail = governing_pass_at_head(passes, pr=pr, head_sha=head_sha, now=clock, ttl_hours=ttl_hours)
    if detail == "rejected_at_head":
        return False, detail
    known_shas = tuple(row.head_sha for row in passes)
    families = {
        reviewer_family(row)
        for row in passes
        if row.pr == pr
        and row.verdict == "approve"
        and head_sha_matches(row.head_sha, head_sha, known_shas=known_shas)
        and _fresh(row, clock, ttl_hours)
    }
    families -= {"", author_family}
    if len(families) < quorum:
        return False, f"family_quorum_short:{len(families)}/{quorum}"
    return True, f"family_quorum_met:{','.join(sorted(families))}"
