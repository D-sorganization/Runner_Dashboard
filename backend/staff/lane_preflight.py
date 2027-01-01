"""Script-checkable lane launch preflight (#5684).

Before a lane launches, a caller runs :func:`check_lane_launch` — a pure
check, not an agent turn — to confirm the lane identity is eligible and
nothing known blocks completion. A head recorded as blocked must not be
relaunched: the same head stays refused until the block changes (a new
head, or the caller stops passing that head as blocked after an override
clears it in the ledger). A new head is never refused by an old block.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from head_sha import normalize_head_sha

#: Personal logins / token-shaped identities are never eligible lane identities.
_INELIGIBLE_IDENTITIES = frozenset({"dieterolson"})
_INELIGIBLE_PREFIXES = ("ghp_", "gho_", "github_pat_", "ghx_")


@dataclass(frozen=True)
class LaunchPreflight:
    """Preflight verdict: ``allowed`` plus every refusal reason (empty when allowed)."""

    allowed: bool
    reasons: tuple[str, ...] = ()


def _require_text(value: object, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError(f"{name} must be a str, got {type(value).__name__}")
    return value.strip()


def _text_items(value: object, name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValueError(f"{name} must be an iterable of str")
    items: list[str] = []
    for item in value:
        text = _require_text(item, name)
        if not text:
            raise ValueError(f"{name} entries must not be blank")
        items.append(text)
    return tuple(items)


def _head_matches(recorded: str, head: str) -> bool:
    """Ledger prefix semantics: ``head.startswith(h) or h.startswith(head[:8])``."""
    return bool(recorded) and (head.startswith(recorded) or recorded.startswith(head[:8]))


def check_lane_launch(
    *,
    lane_identity: str,
    provider: str,
    repo: str,
    pr: int,
    head_sha: str,
    blocked_heads: Iterable[str] = (),
    known_blockers: Iterable[str] = (),
    identity_eligible: bool = True,
) -> LaunchPreflight:
    """Decide whether a lane may launch for ``repo``#``pr`` at ``head_sha``.

    Pre: ``repo``/``provider`` are non-blank strings, ``pr`` is a positive
    ``int`` (bools, floats — including NaN/inf — and strings refused),
    ``head_sha`` and every ``blocked_heads`` entry are hex object ids, every
    ``known_blockers`` entry is a non-blank string, and ``identity_eligible``
    is a real ``bool``. Violations raise ``ValueError`` (Design by Contract:
    a malformed check is never silently read as a pass).
    Post: ``allowed`` is True exactly when no refusal reason was found; a
    blocked head refuses only that head, so a new head after a block launches.
    """
    identity = _require_text(lane_identity, "lane_identity")
    if not _require_text(provider, "provider"):
        raise ValueError("provider must not be blank")
    if not _require_text(repo, "repo"):
        raise ValueError("repo must not be blank")
    if type(pr) is not int or pr < 1:
        raise ValueError(f"pr must be a positive int, got {pr!r}")
    if type(identity_eligible) is not bool:
        raise ValueError(f"identity_eligible must be a bool, got {identity_eligible!r}")
    head = normalize_head_sha(head_sha)
    blocked = tuple(normalize_head_sha(h) for h in _text_items(blocked_heads, "blocked_heads"))
    blockers = _text_items(known_blockers, "known_blockers")

    reasons: list[str] = []
    lowered = identity.lower()
    if not identity or lowered in _INELIGIBLE_IDENTITIES or lowered.startswith(_INELIGIBLE_PREFIXES):
        reasons.append(f"ineligible lane identity: {identity or '<blank>'}")
    elif not identity_eligible:
        reasons.append(f"lane identity reported ineligible: {identity}")
    for recorded in blocked:
        if _head_matches(recorded, head):
            reasons.append(f"head {head[:8]} is blocked ({recorded[:8]}); do not relaunch unchanged")
    reasons.extend(f"known blocker: {b}" for b in blockers)
    return LaunchPreflight(allowed=not reasons, reasons=tuple(reasons))
