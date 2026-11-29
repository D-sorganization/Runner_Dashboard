"""Single-flight, TTL, budget-bounded read-through cache for coordination reads.

Concurrent readers of one key must produce exactly one upstream call, a finished
read must be reused until its TTL expires, and a read that cannot finish inside the
caller's remaining budget must fall back to the last-known value instead of pushing
the response past the route deadline. Coordination has two such reads (claim checks
#4592, the job-board issue listing #4702); they belong in one place so the rules
cannot drift apart between copies of them.

``read`` returns a ``ReadResult`` whose ``status`` is:

``FRESH``
    the value came from ``loader``, or from an entry inside its TTL.
``STALE``
    the last-known entry, with ``reason`` (``BUDGET``, ``ERROR``, ``INVALIDATED``);
    callers must mark the result incomplete.
``EMPTY``
    nothing usable. ``reason`` is ``TOO_OLD`` when an entry exists but exceeds
    ``max_stale_seconds``, otherwise the same as STALE's.

Invariant: ``loader`` never runs while a fresh entry exists, even if the in-flight
future for that entry already drained, and an entry written by a load that started
before a ``reset`` is never served.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("dashboard.coordination.single_flight_cache")

FRESH = "fresh"
STALE = "stale"
EMPTY = "empty"

BUDGET = "budget"
ERROR = "error"
INVALIDATED = "invalidated"
TOO_OLD = "too_old"


@dataclass(frozen=True)
class CacheEntry:
    """One completed upstream read, stamped with the generation that produced it."""

    value: Any
    completed_mono: float
    generation: int


@dataclass(frozen=True)
class ReadResult:
    """Outcome of :meth:`SingleFlightCache.read`; ``value`` is None when EMPTY."""

    status: str
    entry: CacheEntry | None = None
    reason: str | None = None

    @property
    def fresh(self) -> bool:
        return self.status == FRESH

    @property
    def value(self) -> Any:
        return None if self.entry is None else self.entry.value


class SingleFlightCache:
    """Keyed read-through cache: one upstream call per key, TTL reuse, budget fallback."""

    def __init__(
        self,
        *,
        name: str,
        max_workers: int = 2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Preconditions: ``name`` non-empty, ``max_workers`` >= 1, ``clock`` monotonic."""
        self._name = name
        self._max_workers = max(1, int(max_workers))
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, CacheEntry] = {}
        self._inflight: dict[str, Future[CacheEntry]] = {}
        self._generation = 0
        self._pool: ThreadPoolExecutor | None = None

    def read(
        self,
        key: str,
        loader: Callable[[], Any],
        *,
        ttl_seconds: float,
        budget_seconds: float,
        max_stale_seconds: float | None = None,
    ) -> ReadResult:
        """Serve ``key``, calling ``loader`` at most once per generation.

        ``budget_seconds`` bounds only the wait for upstream work, so a caller under a
        response deadline passes the time it has left. ``max_stale_seconds`` refuses
        fallbacks older than that.
        """
        ttl = max(0.0, float(ttl_seconds))
        deadline = self._clock() + max(0.0, float(budget_seconds))

        hit = self._fresh_hit(key, ttl)
        if hit is not None:
            return ReadResult(FRESH, hit)

        future = self._shared_load(key, loader, ttl)
        try:
            entry = future.result(timeout=max(0.0, deadline - self._clock()))
        except FuturesTimeoutError:
            log.warning("%s: %s missed the upstream budget", self._name, key)
            return self._fallback(key, reason=BUDGET, max_stale_seconds=max_stale_seconds)
        except Exception as exc:  # noqa: BLE001 — the caller decides what any failure means
            log.warning("%s: %s failed upstream: %s", self._name, key, exc)
            return self._fallback(key, reason=ERROR, max_stale_seconds=max_stale_seconds)

        with self._lock:
            current = self._generation
        if entry.generation != current:
            log.warning("%s: %s was invalidated while loading", self._name, key)
            return self._fallback(key, reason=INVALIDATED, max_stale_seconds=max_stale_seconds)
        return ReadResult(FRESH, entry)

    def reset(self) -> None:
        """Drop every entry and in-flight load, as a process restart would."""
        with self._lock:
            self._cache.clear()
            self._inflight.clear()
            self._generation += 1

    def _fresh_hit(self, key: str, ttl: float) -> CacheEntry | None:
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is None or hit.generation != self._generation:
                return None
            if now - hit.completed_mono < ttl:
                return hit
        return None

    def _fallback(self, key: str, *, reason: str, max_stale_seconds: float | None) -> ReadResult:
        with self._lock:
            stale = self._current_entry(key)
        if stale is None:
            return ReadResult(EMPTY, None, reason)
        if max_stale_seconds is not None and self._clock() - stale.completed_mono > float(max_stale_seconds):
            return ReadResult(EMPTY, None, TOO_OLD)
        return ReadResult(STALE, stale, reason)

    def _current_entry(self, key: str) -> CacheEntry | None:
        hit = self._cache.get(key)
        if hit is None or hit.generation != self._generation:
            return None
        return hit

    def _shared_load(self, key: str, loader: Callable[[], Any], ttl: float) -> Future[CacheEntry]:
        with self._lock:
            inflight = self._inflight.get(key)
            if inflight is not None:
                return inflight
            # A done callback removes a finished future from _inflight, so a caller that
            # already passed _fresh_hit could otherwise submit the upstream call again for
            # a value the cache holds. Re-check under this same lock acquisition so one
            # fresh entry never costs two fetches.
            cached = self._current_entry(key)
            if cached is not None and self._clock() - cached.completed_mono < ttl:
                resolved: Future[CacheEntry] = Future()
                resolved.set_result(cached)
                return resolved
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix=self._name)
            generation = self._generation
            future = self._pool.submit(self._compute_and_store, key, loader, generation)
            self._inflight[key] = future
            future.add_done_callback(lambda completed: self._drop_inflight(key, completed))
            return future

    def _compute_and_store(self, key: str, loader: Callable[[], Any], generation: int) -> CacheEntry:
        entry = CacheEntry(value=loader(), completed_mono=self._clock(), generation=generation)
        with self._lock:
            if generation == self._generation:
                self._cache[key] = entry
        return entry

    def _drop_inflight(self, key: str, future: Future[CacheEntry]) -> None:
        with self._lock:
            if self._inflight.get(key) is future:
                self._inflight.pop(key, None)
