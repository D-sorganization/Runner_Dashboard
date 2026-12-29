"""One heartbeat-TTL expiry contract for presence, claims, and lane holds (#4598).

Presence rows (hub registry and board replay), durable claims, job leases, and lane
holds all ask the same two questions: *is this deadline past?* and *may this write
renew its owner?* Keeping the answer in one place stops them drifting apart and
makes an expiry an epoch fence rather than a plain timeout: a write after expiry
starts a new epoch, it never resumes the dead one.

DbC invariants:

* :func:`parse_expires` — pre: ``None``, a blank string, an ISO-8601 string (``Z``
  or numeric offset, naive read as UTC), a POSIX timestamp, or a ``datetime``.
  Post: epoch seconds, or ``None`` when no deadline is known. A malformed
  non-empty value raises ``ValueError``; it must not silently become an immortal
  lease.
* :func:`is_expired` — post: ``True`` iff a deadline is known and ``now >= it``.
  The boundary itself is dead, so heartbeat and reader agree on one rule.
* :func:`require_live` — post: returns for a live deadline, raises
  :class:`LeaseExpiredError` at or past it.
* :func:`is_stale_event` — post: ``True`` iff the event time is strictly older
  than the stored fact, which is the claims mirror's ``as_of`` reorder tolerance.
"""

from __future__ import annotations

from datetime import UTC, datetime


def portable_lease_seconds(value: object) -> float | None:
    """Accept numeric Unix seconds from 1970 through 3000 on every platform.

    The upper bound is 3001-01-01 UTC, exclusive. Check both bounds before
    conversion so NaN, infinities and arbitrarily large integers fail closed.
    """
    if (type(value) is int or type(value) is float) and 0 <= value < 32_535_216_000:
        return float(value)
    return None


class LeaseExpiredError(Exception):
    """A heartbeat or event arrived for an epoch whose deadline already passed (#4598)."""


def parse_expires(value: object) -> float | None:
    """Epoch-seconds deadline for ``value``; ``None`` when no deadline is known."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return moment.timestamp()
    if isinstance(value, bool):  # bool is an int; it is never a meaningful timestamp
        raise ValueError(f"unsupported expiry value {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"malformed expiry {value!r}; expected ISO-8601 or epoch seconds") from exc
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def is_expired(expires_at: object, *, now: float) -> bool:
    """Whether ``expires_at`` has passed at ``now`` (the deadline instant itself is dead)."""
    deadline = parse_expires(expires_at)
    return deadline is not None and now >= deadline


def require_live(expires_at: object, *, now: float, what: str) -> None:
    """Raise :class:`LeaseExpiredError` unless ``expires_at`` is still in the future."""
    if is_expired(expires_at, now=now):
        raise LeaseExpiredError(f"{what} expired at {expires_at!r}; a late heartbeat cannot renew it")


def is_stale_event(event_at: float, stored_at: float) -> bool:
    """Whether an event is strictly older than the fact already stored."""
    return float(event_at) < float(stored_at)
