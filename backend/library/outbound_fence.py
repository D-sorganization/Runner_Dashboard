"""ADR 0009 PUBLIC-only outbound payload fence for paid retrieval (#5159).

Any text leaving the host for a paid retrieval service must be classified
``Level.PUBLIC``. One non-public item refuses the whole payload, before any
request is built, and the refusal names only the item index -- never its text.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from private_mode import Level


class OutboundFenceViolation(PermissionError):
    """A payload carried non-PUBLIC or unclassified text."""


@dataclass(frozen=True)
class OutboundItem:
    text: str
    level: Level


def require_public_payload(items: Sequence[OutboundItem]) -> tuple[str, ...]:
    """Return the payload texts iff every item is explicitly ``Level.PUBLIC``.

    Precondition: ``items`` is non-empty and every ``level`` is a ``Level``.
    Postcondition: the returned tuple preserves order and contains only PUBLIC text.
    """
    if not items:
        raise OutboundFenceViolation("outbound payload is empty")
    for index, item in enumerate(items):
        if not isinstance(item.level, Level) or item.level is not Level.PUBLIC:
            raise OutboundFenceViolation(f"outbound item at index {index} is not Level.PUBLIC")
    return tuple(item.text for item in items)
