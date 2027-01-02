"""Hub-local session registry for cloud lanes and external agents (#4458, epic #2856).

Registration is an epoch-fenced heartbeat (#4598): a live session keeps its epoch and
``started_at`` across renewals, an expired session can only be resumed under a fresh
epoch, and a heartbeat carrying the epoch of a dead registration is refused. That is
what stops a delayed heartbeat from reviving an owner whose TTL already elapsed.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import Any

from coordination.lease_expiry import LeaseExpiredError, is_expired

_lock = threading.RLock()
_sessions: dict[str, dict[str, Any]] = {}
# Highest epoch ever observed per session id, including pruned ones. Kept after the row
# is gone so a late heartbeat for a dead epoch is recognisable instead of resurrecting it.
_epoch_high_water: dict[str, int] = {}


def reset_hub_sessions() -> None:
    """Clear all hub-registered sessions and their epoch tombstones (tests)."""
    with _lock:
        _sessions.clear()
        _epoch_high_water.clear()


def _is_expired(row: dict[str, Any], *, clock: datetime) -> bool:
    """A malformed deadline is data rot, not proof of death, so it never expires."""
    try:
        return is_expired(row.get("expires"), now=clock.timestamp())
    except ValueError:
        return False


def _epoch_of(row: dict[str, Any]) -> int:
    try:
        return max(1, int(row.get("epoch") or 1))
    except (TypeError, ValueError):
        return 1


def _presented_epoch(row: dict[str, Any]) -> int | None:
    """The epoch a caller claims to own; ``None`` for clients that do not track one yet."""
    raw = row.get("epoch")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        epoch = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"epoch must be a positive integer, got {raw!r}") from exc
    if epoch <= 0:
        raise ValueError(f"epoch must be a positive integer, got {raw!r}")
    return epoch


def _prune(now: datetime | None = None) -> None:
    clock = now or datetime.now(UTC)
    expired = [sid for sid, row in _sessions.items() if _is_expired(row, clock=clock)]
    for sid in expired:
        row = _sessions.pop(sid)
        _epoch_high_water[sid] = max(_epoch_high_water.get(sid, 0), _epoch_of(row))


def upsert(row: dict[str, Any]) -> dict[str, Any]:
    """Register or heartbeat one hub session, fenced by its owner epoch (#4598).

    Pre: ``row["session"]`` is non-empty; ``row.get("epoch")`` is the epoch the caller
    believes it owns, or ``None`` for a client that does not track epochs yet.
    Post: a live row keeps its epoch and ``started_at``; an expired session is resumed
    only under a new epoch; a heartbeat presenting the epoch of a dead registration is
    refused with :class:`LeaseExpiredError` and leaves the registry unchanged.
    """
    session = str(row.get("session") or "").strip()
    if not session:
        raise ValueError("session is required")
    presented = _presented_epoch(row)
    with _lock:
        _prune()
        current = _sessions.get(session)
        if current is not None:
            live_epoch = _epoch_of(current)
            if presented is not None and presented != live_epoch:
                raise LeaseExpiredError(
                    f"hub session {session!r} is at epoch {live_epoch}; "
                    f"a heartbeat for epoch {presented} cannot renew it"
                )
            stored = {
                **row,
                "session": session,
                "source": "hub",
                "epoch": live_epoch,
                "started_at": current.get("started_at") or row.get("started_at"),
            }
        else:
            prior = _epoch_high_water.get(session, 0)
            if presented is not None and presented <= prior:
                raise LeaseExpiredError(
                    f"hub session {session!r} epoch {presented} already expired; register a new epoch instead of "
                    "heartbeating a dead owner"
                )
            stored = {**row, "session": session, "source": "hub", "epoch": max(prior + 1, presented or 0)}
        _sessions[session] = stored
        return dict(stored)


def list_sessions(repo: str | None = None) -> list[dict[str, Any]]:
    """Live hub sessions, optionally filtered by repo (case-insensitive)."""
    with _lock:
        _prune()
        rows = [dict(r) for r in _sessions.values()]
    if repo:
        wanted = repo.casefold()
        rows = [r for r in rows if str(r.get("repo") or "").casefold() == wanted]
    return rows


def with_hub_machines(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy ``rows``, filling a missing ``machine`` or ``target`` from the hub registration.

    Board presence carries no machine, and it replaces the hub row of the same session
    in the merged session list, so the host has to be joined back by session id (#5217).
    """
    registered = {row["session"]: row for row in list_sessions()}
    out: list[dict[str, Any]] = []
    for row in rows:
        hub = registered.get(str(row.get("session") or ""), {})
        fill = {
            key: hub[key]
            for key in ("machine", "target", "model", "reasoning", "effort", "surface")
            if hub.get(key) and not row.get(key)
        }
        out.append({**row, **fill})
    return out
