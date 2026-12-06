"""Author-lane pull-request handoff (issue 4931).

The handoff line asks for an independent review. It is not an owner hold.
"""

from __future__ import annotations

AUTHOR_HANDOFF = "Next step: independent exact-head review"
_OWNER_HOLDS = (
    "deliberately unarmed",
    "intentionally unarmed",
    "do not merge",
    "leave unarmed",
    "needs-owner",
)


def author_handoff_line() -> str:
    """Return the only next-step sentence an author lane may write."""
    return AUTHOR_HANDOFF


def owner_hold_phrase(body: str) -> str | None:
    """Return the owner-hold phrase in ``body``, if one is present.

    Author text such as "Do not arm (this head)" is not an owner hold.
    """
    lowered = body.lower()
    for phrase in _OWNER_HOLDS:
        if phrase in lowered:
            return phrase
    return None
