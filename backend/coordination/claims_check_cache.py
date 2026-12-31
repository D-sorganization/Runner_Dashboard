"""In-process cache for GET ``check_agent_claim`` (#4592).

Concurrent reads for the same ``repo#issue`` share one RM subprocess. A fresh
result is kept for a short TTL; when a read cannot finish within the request
budget, callers receive the last known payload with ``stale: true`` (or 503 when
nothing is cached yet).
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from coordination import claim_telemetry, claims
from time_utils import utc_now_iso

DEFAULT_TTL_SECONDS = 45.0
DEFAULT_BUDGET_SECONDS = 8.0
DEFAULT_RETRY_AFTER_SECONDS = 5.0

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="claims-check")
_lock = threading.Lock()
_cache: dict[str, _CacheEntry] = {}
_inflight: dict[str, Future[_CacheEntry]] = {}
# One generation per ``repo#issue``: a write on one issue must not discard the
# fresh or stale fallback entries cached for every other issue.
_generations: dict[str, int] = {}
_clock = time.monotonic


@dataclass(frozen=True)
class _CacheEntry:
    payload: dict[str, Any]
    as_of: str
    completed_mono: float
    generation: int


class ClaimCheckUnavailable(RuntimeError):
    """No cached claim status and the budget elapsed before RM answered."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after if retry_after is not None else _retry_after_seconds()

    def to_detail(self) -> dict[str, str]:
        return {
            "error": str(self),
            "guidance": "Retry once with jitter after Retry-After; do not hammer this endpoint in lockstep.",
        }


def reset() -> None:
    """Drop cached reads and in-flight work (tests)."""
    with _lock:
        # Bump before clearing so a load still running from before the reset can
        # never store its result afterwards.
        for key in {*_cache, *_inflight, *_generations}:
            _generations[key] = _generations.get(key, 0) + 1
        _cache.clear()
        _inflight.clear()


def invalidate(repo: str, issue: int) -> None:
    """Drop one ``repo#issue`` entry after a write changed claim state."""
    key = _cache_key(repo, issue)
    with _lock:
        _cache.pop(key, None)
        _inflight.pop(key, None)
        _generations[key] = _generations.get(key, 0) + 1


def invalidate_repo(repo: str) -> None:
    """Drop every cached claim read for ``repo`` (e.g. presence release)."""
    prefix = f"{repo.casefold()}#"
    with _lock:
        for key in {*_cache, *_inflight, *_generations}:
            if key.startswith(prefix):
                _cache.pop(key, None)
                _inflight.pop(key, None)
                _generations[key] = _generations.get(key, 0) + 1


def read(repo: str, issue: int, *, budget_seconds: float | None = None) -> dict[str, Any]:
    """Return claim status with ``as_of`` / ``stale`` metadata.

    ``budget_seconds`` overrides the process budget for one caller (the job
    board passes the time it has left so one slow check cannot outlive the
    coordination response deadline).
    """
    request_id = uuid.uuid4().hex
    with claim_telemetry.claims_request_scope(request_id):
        return _read_bound(repo, issue, budget_seconds=budget_seconds, request_id=request_id)


def _read_bound(repo: str, issue: int, *, budget_seconds: float | None, request_id: str) -> dict[str, Any]:
    budget = _budget_seconds() if budget_seconds is None else max(0.0, float(budget_seconds))
    deadline = _clock() + budget
    started = _clock()

    hit = _fresh_hit(repo, issue)
    if hit is not None:
        envelope = _envelope(hit, stale=False)
        _record_read(envelope, started)
        return envelope

    future = _shared_load(repo, issue, request_id)
    remaining = deadline - _clock()
    try:
        entry = future.result(timeout=max(0.0, remaining))
    except FuturesTimeoutError as exc:
        stale = _stale_hit(repo, issue)
        if stale is not None:
            envelope = _envelope(stale, stale=True)
            _record_read(envelope, started)
            return envelope
        _record_budget_exceeded(started)
        raise ClaimCheckUnavailable(
            "claim check not ready within request budget and no cached result",
            retry_after=_retry_after_seconds(),
        ) from exc

    if entry.generation != _current_generation(_cache_key(repo, issue)):
        stale = _stale_hit(repo, issue)
        if stale is not None:
            envelope = _envelope(stale, stale=True)
            _record_read(envelope, started)
            return envelope
        _record_budget_exceeded(started)
        raise ClaimCheckUnavailable(
            "claim check was invalidated while loading",
            retry_after=_retry_after_seconds(),
        )

    envelope = _envelope(entry, stale=False)
    _record_read(envelope, started)
    return envelope


def _ttl_seconds() -> float:
    return float(os.environ.get("CLAIMS_CHECK_CACHE_TTL_SECONDS", DEFAULT_TTL_SECONDS))


def _budget_seconds() -> float:
    return float(os.environ.get("CLAIMS_CHECK_REQUEST_BUDGET_SECONDS", DEFAULT_BUDGET_SECONDS))


def _retry_after_seconds() -> float:
    return float(os.environ.get("CLAIMS_CHECK_RETRY_AFTER_SECONDS", DEFAULT_RETRY_AFTER_SECONDS))


def _current_generation(key: str) -> int:
    with _lock:
        return _generations.get(key, 0)


def _cache_key(repo: str, issue: int) -> str:
    return f"{repo.casefold()}#{issue}"


def _loader(repo: str, issue: int) -> dict[str, Any]:
    return claims.check(repo, issue)


def _compute(repo: str, issue: int, generation: int) -> _CacheEntry:
    payload = _loader(repo, issue)
    return _CacheEntry(payload=payload, as_of=utc_now_iso(), completed_mono=_clock(), generation=generation)


def _drop_inflight(key: str, future: Future[_CacheEntry]) -> None:
    with _lock:
        if _inflight.get(key) is future:
            _inflight.pop(key, None)


def _compute_and_store(repo: str, issue: int, generation: int, key: str, request_id: str) -> _CacheEntry:
    with claim_telemetry.claims_request_scope(request_id):
        entry = _compute(repo, issue, generation)
    with _lock:
        if generation == _generations.get(key, 0):
            _cache[key] = entry
    return entry


def _shared_load(repo: str, issue: int, request_id: str) -> Future[_CacheEntry]:
    key = _cache_key(repo, issue)
    with _lock:
        inflight = _inflight.get(key)
        if inflight is not None:
            return inflight
        # A completed future may have been removed from _inflight by its done
        # callback before all callers reached here. If _cache already has a
        # fresh entry for this generation, return a resolved future so callers
        # never submit a second _loader call.
        cached = _cache.get(key)
        now = _clock()
        if (
            cached is not None
            and cached.generation == _generations.get(key, 0)
            and now - cached.completed_mono < _ttl_seconds()
        ):
            resolved: Future[_CacheEntry] = Future()
            resolved.set_result(cached)
            return resolved
        generation = _generations.get(key, 0)
        future = _pool.submit(_compute_and_store, repo, issue, generation, key, request_id)
        _inflight[key] = future
    # A loader can fail before registration. In that case Future runs cleanup
    # inline, and _drop_inflight must be free to take the lock. Its identity
    # check protects a replacement installed after an intervening invalidation.
    future.add_done_callback(lambda completed: _drop_inflight(key, completed))
    return future


def _fresh_hit(repo: str, issue: int) -> _CacheEntry | None:
    key = _cache_key(repo, issue)
    now = _clock()
    with _lock:
        hit = _cache.get(key)
        if hit is None or hit.generation != _generations.get(key, 0):
            return None
        if now - hit.completed_mono < _ttl_seconds():
            return hit
    return None


def _stale_hit(repo: str, issue: int) -> _CacheEntry | None:
    key = _cache_key(repo, issue)
    with _lock:
        hit = _cache.get(key)
        if hit is None:
            return None
        return hit if hit.generation == _generations.get(key, 0) else None


def _age_sec(as_of: str) -> float:
    text = as_of.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
    except ValueError:
        return 0.0
    return max(0.0, (datetime.now(UTC) - parsed).total_seconds())


def _envelope(entry: _CacheEntry, *, stale: bool) -> dict[str, Any]:
    out = dict(entry.payload)
    out["as_of"] = entry.as_of
    out["stale"] = stale
    if stale:
        out["age_sec"] = round(_age_sec(entry.as_of), 3)
    return out


def _classify(envelope: dict[str, Any]) -> str:
    """Map a claim-check envelope to a telemetry result kind."""
    if envelope.get("stale"):
        return "stale"
    if envelope.get("available") is False:
        return "unavailable"
    if envelope.get("held"):
        return "held"
    return "available"


def _maybe_record_expired_hold(envelope: dict[str, Any]) -> None:
    """Record a held claim whose ``expires_at`` is already in the past (#4595 holds-older-than-TTL)."""
    if not envelope.get("held") or not envelope.get("expires_at"):
        return
    age = _age_sec(str(envelope["expires_at"]))
    if age > 0.0:
        claim_telemetry.record_expired_hold(age)


def _record_read(envelope: dict[str, Any], started: float) -> None:
    claim_telemetry.record_claim_check(_clock() - started, _classify(envelope))
    _maybe_record_expired_hold(envelope)


def _record_budget_exceeded(started: float) -> None:
    """A claims read could not finish within the request budget and had no stale result."""
    claim_telemetry.record_blocked_exit("budget_exceeded")
    claim_telemetry.record_claim_check(_clock() - started, "unavailable_budget")
