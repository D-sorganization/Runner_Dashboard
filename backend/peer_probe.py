"""Confirm a timed-out, read-only fleet probe without doubling the caller's wait."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx
from dashboard_config import HttpTimeout

_T = TypeVar("_T")
_RETRY_WINDOW_S = 0.7
# Fit both attempts below the fleet status cold wait (read timeout + 1 s).
_METRICS_BUDGET_S = HttpTimeout.FLEET_NODE_PROBE_READ_S + _RETRY_WINDOW_S


async def read_peer(probe: Callable[[], Awaitable[_T]], *, budget_s: float = _METRICS_BUDGET_S) -> _T:
    """Retry only timeouts, once. The caller's budget includes the backoff and both attempts.

    The callable must issue a fresh idempotent read. HTTP errors and cancellation
    propagate immediately so an access refusal cannot turn into a cached success.
    """
    if budget_s <= 0:
        raise ValueError("peer read budget must be positive")
    retry_s = min(_RETRY_WINDOW_S, budget_s / 4)
    try:
        async with asyncio.timeout(budget_s - retry_s):
            return await probe()
    except (TimeoutError, httpx.TimeoutException):
        pass

    try:
        async with asyncio.timeout(retry_s):
            await asyncio.sleep(min(0.05, retry_s / 10))
            return await probe()
    except TimeoutError as exc:
        # Fleet status classifies HTTPX timeouts separately from other errors.
        raise httpx.ReadTimeout("peer confirmation timed out") from exc
