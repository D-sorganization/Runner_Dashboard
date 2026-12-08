"""TTL cache for the job-board open-issues listing (#4702).

``GET /api/coordination/jobs`` shelled out to ``gh api --paginate`` for the full
open-issues list on every request. That one call alone can consume most of the
coordination response budget (the route hands ``list_jobs`` 3.5s of its 4.0s
timeout) and turn an otherwise-usable board into a bare 503. Routing the listing
through the shared single-flight cache makes a fresh hit cost no GitHub call, and
bounds a cold fetch by the caller's remaining deadline instead of a fixed guess.

``complete=False`` means the listing is last-known rather than freshly verified.
Showing it is safe because the board is advisory: claiming runs through
``jobs._assert_claimable``, which re-fetches that issue and re-checks its lease
without this cache, so a stale listing can omit a job but never authorise one. An
entry older than ``JOB_BOARD_ISSUE_LIST_MAX_STALE_SECONDS`` is dropped rather than
served, because a board that far out of date is not worth acting on either.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from coordination import single_flight_cache as _single_flight

DEFAULT_TTL_SECONDS = 60.0
DEFAULT_BUDGET_SECONDS = 2.5
DEFAULT_MAX_STALE_SECONDS = 900.0

RELATED_TTL_SECONDS = 60.0
RELATED_BUDGET_SECONDS = 0.5
RELATED_MAX_STALE_SECONDS = 180.0

_cache = _single_flight.SingleFlightCache(name="job-board-issues", max_workers=2)
_related_cache = _single_flight.SingleFlightCache(name="coordination-related-issues", max_workers=2)


def reset() -> None:
    """Drop cached listings and in-flight loads, as a process restart would (tests)."""
    _cache.reset()


def reset_related() -> None:
    """Drop the related-issue listing and its in-flight loads (tests)."""
    _related_cache.reset()


def read(
    repo_full: str,
    loader: Callable[[], list[dict[str, Any]]],
    *,
    budget_seconds: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return ``(issues, complete)`` for one repo's open issues.

    The wait for a cold fetch is the smaller of ``budget_seconds`` (the caller's time
    left) and the configured budget, so a caller with slack to spare still cannot let
    this listing eat the whole coordination response.

    Post: ``complete`` is True exactly when ``issues`` came from ``loader``, or from
    a cache entry that ``loader`` produced inside its TTL.
    """
    result = _cache.read(
        _cache_key(repo_full),
        loader,
        ttl_seconds=_ttl_seconds(),
        budget_seconds=_budget(budget_seconds),
        max_stale_seconds=_max_stale_seconds(),
    )
    if result.status in (_single_flight.FRESH, _single_flight.STALE):
        return list(result.value), result.fresh
    return [], False


def read_related(
    repo_full: str,
    loader: Callable[[], list[dict[str, Any]]],
    *,
    budget_seconds: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return ``(issues, complete)`` for the related-issue block (#4947).

    This listing is advisory prompt context, so it gets a tighter budget and stale
    window than the job board: a coding agent must not wait on a cold GitHub fetch
    to start work. A budget miss returns ``([], False)`` and the caller omits the
    block. Concurrent lookups for one repo share a single upstream load.
    """
    result = _related_cache.read(
        _cache_key(repo_full),
        loader,
        ttl_seconds=_related_ttl_seconds(),
        budget_seconds=_related_budget(budget_seconds),
        max_stale_seconds=_related_max_stale_seconds(),
    )
    if result.status in (_single_flight.FRESH, _single_flight.STALE):
        return list(result.value), result.fresh
    return [], False


def _budget(budget_seconds: float | None) -> float:
    configured = _budget_seconds()
    if budget_seconds is None:
        return configured
    return min(configured, max(0.0, float(budget_seconds)))


def _cache_key(repo_full: str) -> str:
    return repo_full.strip().casefold()


def _ttl_seconds() -> float:
    return float(os.environ.get("JOB_BOARD_ISSUE_LIST_TTL_SECONDS", DEFAULT_TTL_SECONDS))


def _budget_seconds() -> float:
    return float(os.environ.get("JOB_BOARD_ISSUE_LIST_BUDGET_SECONDS", DEFAULT_BUDGET_SECONDS))


def _max_stale_seconds() -> float:
    return float(os.environ.get("JOB_BOARD_ISSUE_LIST_MAX_STALE_SECONDS", DEFAULT_MAX_STALE_SECONDS))


def _related_budget(budget_seconds: float | None) -> float:
    configured = _related_budget_seconds()
    if budget_seconds is None:
        return configured
    return min(configured, max(0.0, float(budget_seconds)))


def _related_ttl_seconds() -> float:
    return float(os.environ.get("COORDINATION_RELATED_TTL_SECONDS", RELATED_TTL_SECONDS))


def _related_budget_seconds() -> float:
    return float(os.environ.get("COORDINATION_RELATED_BUDGET_SECONDS", RELATED_BUDGET_SECONDS))


def _related_max_stale_seconds() -> float:
    return float(os.environ.get("COORDINATION_RELATED_MAX_STALE_SECONDS", RELATED_MAX_STALE_SECONDS))
