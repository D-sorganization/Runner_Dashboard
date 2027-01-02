"""Shared field contracts for record validators (issue #941).

Small value checks that more than one record module needs live here, so each
module does not carry a copy-paste twin (see
``tests/test_no_duplicate_top_level_functions.py``). Error messages name the
field only and never echo the rejected value.
"""

from __future__ import annotations

from typing import Any


def require_nonempty_str(value: Any, name: str) -> str:
    """Contract: ``value`` is a string with non-blank content, returned stripped."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()
