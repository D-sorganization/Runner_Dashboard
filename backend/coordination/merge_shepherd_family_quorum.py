"""WP7: exact-head N=2 model-family quorum review gate (#5043, hardened in #5100).

A single independent approve proves one other vendor read the head. The quorum gate
asks for approvals from ``quorum`` *distinct* model families at the exact head, none of
them the author's family, so two models from one vendor (``gpt-6.1-sol`` and
``gpt-6-luna``) are one vote, not two.

Every attributable actor is reduced to its *latest* verdict per family partition before
the gate counts anything (#5100): a family that approved and then rejected, commented or
withdrew contributes no stale approval, and any partition whose latest verdict is a
reject vetoes the head until that same partition supersedes it. Unattributable actors
(humans, the shared fleet App without a model slug) can never approve, but their rejects
still bind.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from coordination.merge_shepherd_exact_head import (
    _MULTI_VENDOR_ROUTERS as _MULTI_VENDOR_ROUTERS,
)
from coordination.merge_shepherd_exact_head import (
    _UNATTRIBUTABLE_FAMILIES as _UNATTRIBUTABLE_FAMILIES,
)
from coordination.merge_shepherd_exact_head import (
    DEFAULT_REVIEW_PASS_TTL_HOURS,
    HeadReviewPass,
    _validate_freshness_args,
    head_sha_matches,
    parse_fresh_recorded_at,
    resolve_actor_family,
)
from coordination.merge_shepherd_exact_head import (
    _model_family as _model_family,
)
from coordination.merge_shepherd_exact_head import (
    resolve_author_family as resolve_author_family,
)
from head_sha import is_head_sha

DEFAULT_FAMILY_QUORUM = 2

_VERDICT_ALIASES: dict[str, frozenset[str]] = {
    "approve": frozenset({"approve", "approved", "pass"}),
    "reject": frozenset({"reject", "rejected", "request_changes", "changes_requested", "fail"}),
    "withdraw": frozenset({"withdraw", "withdrawn", "dismiss", "dismissed"}),
}

#: Fail-closed rank at one identical timestamp: an objection outranks a retraction,
#: which outranks a neutral comment, which outranks an approval.
_VERDICT_TIE_RANK: dict[str, int] = {"reject": 3, "withdraw": 2, "comment": 1, "approve": 0}


def _normalize_verdict(raw: object) -> str:
    """Canonical verdict token, ``""`` for an invalid/blank row.

    Post: ``"approve"``/``"reject"``/``"withdraw"`` for their alias sets, ``"comment"`` for
    any other non-empty string (neutral, but it supersedes a prior approval in its
    partition), and ``""`` when ``raw`` is blank or not a string.
    """
    if not isinstance(raw, str):
        return ""
    value = raw.strip().lower()
    if not value:
        return ""
    for canonical, aliases in _VERDICT_ALIASES.items():
        if value in aliases:
            return canonical
    return "comment"


def _verdict_tie_rank(verdict: str) -> int:
    return _VERDICT_TIE_RANK.get(verdict, _VERDICT_TIE_RANK["comment"])


def reviewer_family(row: HeadReviewPass) -> str:
    """Vendor family of the reviewer behind ``row``; ``""`` when it cannot be attributed."""
    return resolve_actor_family(row.reviewer_provider, row.reviewer_model, row.reviewer_login)


def _partition_key(row: HeadReviewPass, idx: int) -> tuple[str, str]:
    """Partition a verdict row by vendor family, or by actor when unattributable.

    Post: all rows that name the same vendor family share one partition, so two models
    from one vendor collapse to one latest verdict. An unattributable row keeps its own
    partition per login (or provider, or sequence position) so one actor's rejection is
    never erased by another's approval.
    """
    family = reviewer_family(row)
    if family:
        return ("family", family)
    actor = row.reviewer_login.strip().lower() or row.reviewer_provider.strip().lower() or f"anon:{idx}"
    return ("unattributable", actor)


def family_quorum_at_head(
    passes: Sequence[HeadReviewPass],
    *,
    pr: int,
    head_sha: str,
    author_provider: str,
    quorum: int = DEFAULT_FAMILY_QUORUM,
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
    author_model: str = "",
    author_login: str = "",
) -> tuple[bool, str]:
    """Whether ``quorum`` distinct non-author families approved ``head_sha`` and none vetoed it.

    Pre: ``quorum`` is an int >= 2 (never a bool), ``head_sha`` is a valid object ID, ``ttl_hours``
    is an int >= 1 and ``now`` (default: current UTC) is timezone-aware; violations raise
    ``ValueError``.
    Post: ``(True, "family_quorum_met:<families>")`` only when every partition's latest
    fresh verdict at this exact head is non-vetoing and at least ``quorum`` distinct
    attributable non-author families have a latest verdict of approve. Otherwise ``False``
    with ``unknown_author_family``, ``rejected_at_head`` or
    ``family_quorum_short:<have>/<need>``.
    """
    if isinstance(quorum, bool) or not isinstance(quorum, int) or quorum < 2:
        raise ValueError(f"quorum must be an int >= 2, got {quorum!r}")
    if not is_head_sha(head_sha):
        raise ValueError("head_sha must be a valid hexadecimal object ID")
    clock = now if now is not None else datetime.now(tz=UTC)
    _validate_freshness_args(now=clock, ttl_hours=ttl_hours)
    author_family = resolve_author_family(author_provider, author_model, author_login)
    if not author_family:
        return False, "unknown_author_family"

    known_shas = tuple({row.head_sha for row in passes if row.pr == pr} | {head_sha})
    # (partition) -> (total-order key, latest normalized verdict)
    reduced: dict[tuple[str, str], tuple[tuple[datetime, int, int], str]] = {}
    for idx, row in enumerate(passes):
        if row.pr != pr:
            continue
        if not head_sha_matches(row.head_sha, head_sha, known_shas=known_shas):
            continue
        parsed_at = parse_fresh_recorded_at(row.recorded_at, now=clock, ttl_hours=ttl_hours)
        if parsed_at is None:
            continue
        verdict = _normalize_verdict(row.verdict)
        if not verdict:
            continue
        order = (parsed_at, _verdict_tie_rank(verdict), idx)
        key = _partition_key(row, idx)
        current = reduced.get(key)
        if current is None or order > current[0]:
            reduced[key] = (order, verdict)

    if any(verdict == "reject" for _, verdict in reduced.values()):
        return False, "rejected_at_head"
    approved = {
        key_id
        for (kind, key_id), (_, verdict) in reduced.items()
        if kind == "family" and key_id != author_family and verdict == "approve"
    }
    if len(approved) < quorum:
        return False, f"family_quorum_short:{len(approved)}/{quorum}"
    return True, f"family_quorum_met:{','.join(sorted(approved))}"
