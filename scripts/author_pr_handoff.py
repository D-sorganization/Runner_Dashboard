"""Author-lane pull-request handoff (issue 4931).

The handoff line asks for an independent review. It is not an owner hold.
The owner-hold vocabulary is the one tuple the auto-arm worker gates on, in
``backend/auto_arm_contract.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from auto_arm_contract import body_hold_phrase  # noqa: E402

AUTHOR_HANDOFF = "Next step: independent exact-head review"


def author_handoff_line() -> str:
    """Return the only next-step sentence an author lane may write."""
    return AUTHOR_HANDOFF


def owner_hold_phrase(body: str) -> str | None:
    """Return the owner-hold phrase in ``body``, if one is present.

    Author text such as "Do not arm (this head)" is not an owner hold.
    """
    return body_hold_phrase(body)
