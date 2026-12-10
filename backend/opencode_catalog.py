"""OpenCode promo-model catalog and shared per-model quota circuit breaker (#5082).

Promo ("free-promo") models are dynamic: each carries a TTL and a lifecycle
state (canary | active | quarantined) and is public-repo only. A single
``QuotaCircuitBreaker`` per model is shared by every lane, so one lane hitting
quota stops all lanes; after the cooldown exactly one half-open probe is let
through.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass

PROMO_TIER = "free-promo"
VALID_STATES: frozenset[str] = frozenset({"canary", "active", "quarantined"})
_DISPATCH_STATES: frozenset[str] = frozenset({"canary", "active"})


class BreakerState(enum.Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class QuotaCircuitBreaker:
    """Closed -> open after N failures -> half-open after cooldown (one probe)."""

    def __init__(self, failure_threshold: int = 3, cooldown_seconds: float = 300.0) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if cooldown_seconds <= 0:
            raise ValueError("cooldown_seconds must be > 0")
        self._threshold = failure_threshold
        self._cooldown = float(cooldown_seconds)
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False

    def state(self, *, now: float) -> BreakerState:
        if self._opened_at is None:
            return BreakerState.CLOSED
        if now - self._opened_at >= self._cooldown:
            return BreakerState.HALF_OPEN
        return BreakerState.OPEN

    def allow(self, *, now: float) -> bool:
        """Return True if a call may proceed; claims the single half-open probe."""
        st = self.state(now=now)
        if st is BreakerState.CLOSED:
            return True
        if st is BreakerState.HALF_OPEN and not self._probe_in_flight:
            self._probe_in_flight = True
            return True
        return False

    def visible(self, *, now: float) -> bool:
        """Non-mutating: could a call be admitted right now (does not claim the probe)?"""
        st = self.state(now=now)
        return st is BreakerState.CLOSED or (st is BreakerState.HALF_OPEN and not self._probe_in_flight)

    def record_success(self, *, now: float) -> None:  # noqa: ARG002 - symmetric API
        self._failures = 0
        self._opened_at = None
        self._probe_in_flight = False

    def record_failure(self, *, now: float) -> None:
        self._probe_in_flight = False
        self._failures += 1
        if self._opened_at is not None or self._failures >= self._threshold:
            self._opened_at = now


@dataclass(frozen=True)
class PromoModel:
    model_id: str
    state: str
    expires_at: float
    tier: str = PROMO_TIER
    public_only: bool = True


class OpenCodeCatalog:
    """Registry of promo models with TTL/state and one shared breaker per model."""

    def __init__(self, failure_threshold: int = 3, cooldown_seconds: float = 300.0) -> None:
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._models: dict[str, PromoModel] = {}
        self._breakers: dict[str, QuotaCircuitBreaker] = {}

    def register(self, model_id: str, *, state: str, ttl_seconds: float, now: float) -> PromoModel:
        if not model_id or not model_id.strip():
            raise ValueError("model_id required")
        if state not in VALID_STATES:
            raise ValueError(f"state must be one of {sorted(VALID_STATES)}")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        entry = PromoModel(model_id=model_id, state=state, expires_at=now + ttl_seconds)
        self._models[model_id] = entry
        self.breaker(model_id)
        return entry

    def breaker(self, model_id: str) -> QuotaCircuitBreaker:
        if model_id not in self._breakers:
            self._breakers[model_id] = QuotaCircuitBreaker(self._threshold, self._cooldown)
        return self._breakers[model_id]

    def _live(self, model_id: str, now: float) -> bool:
        m = self._models.get(model_id)
        return m is not None and m.state in _DISPATCH_STATES and now < m.expires_at

    def dispatchable(self, *, now: float) -> list[str]:
        return [mid for mid in self._models if self._live(mid, now) and self.breaker(mid).visible(now=now)]

    def allow(self, model_id: str, *, now: float) -> bool:
        return self._live(model_id, now) and self.breaker(model_id).allow(now=now)

    def record_failure(self, model_id: str, *, now: float) -> None:
        self.breaker(model_id).record_failure(now=now)

    def record_success(self, model_id: str, *, now: float) -> None:
        self.breaker(model_id).record_success(now=now)


def is_public_repo_allowed(repo: str, allowlist: Iterable[str]) -> bool:
    """Promo models may only touch explicitly allowlisted public repos (case-insensitive)."""
    wanted = (repo or "").strip().lower()
    return bool(wanted) and wanted in {a.strip().lower() for a in allowlist}
