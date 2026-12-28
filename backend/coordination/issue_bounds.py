"""Representability contract for keys that reach SQLite's INTEGER columns (#5485).

SQLite INTEGER is signed 64-bit, so a value outside ``1..MAX_SQLITE_INTEGER``
cannot be bound at all — the driver raises ``OverflowError`` mid-transaction
and the route surfaces an HTTP 500. And because ``True == 1`` and ``1.0 == 1``,
an ``int()`` coercion lets a forged bool/string/float key select issue 1's
claim or job (#5301). The request models, the query routes and both stores
(``ClaimStateStore._key``, ``JobBoardRows._job_key``) share this one rule.
"""

from __future__ import annotations

#: Largest positive value a SQLite INTEGER column can store (signed 64-bit).
MAX_SQLITE_INTEGER = 2**63 - 1


def require_sqlite_int(value: object, name: str) -> int:
    """Contract: a real ``int`` in ``1..MAX_SQLITE_INTEGER``; bool/float/str/NaN/inf are refused, never coerced.

    Raises:
        ValueError: when ``value`` is not a plain positive ``int`` or exceeds
            the SQLite signed 64-bit range; callers map this to HTTP 422.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    if value > MAX_SQLITE_INTEGER:
        raise ValueError(f"{name} must be at most {MAX_SQLITE_INTEGER} (SQLite signed 64-bit), got {value!r}")
    return value
