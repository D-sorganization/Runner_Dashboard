"""Bayesian sequential-stopping tracker for the 1-pass review pilot (#4888 slice 2).

One observation per normal-tier merged PR: escaped defect or clean, under a
Beta prior. Observations fold into the posterior at most every
``update_interval_hours``; no stop before ``min_samples`` (>= 25).
``stop_revert`` sends normal PRs back to two-provider review.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from math import comb
from typing import Any

from staff.review_arm.playbook import PilotConfig


def beta_cdf(x: float, a: int, b: int) -> float:
    """Exact Beta(a, b) CDF at ``x`` for integer ``a, b >= 1``.

    Uses I_x(a, b) = P(Binomial(a + b - 1, x) >= a).
    """
    if type(a) is not int or type(b) is not int or a < 1 or b < 1:
        raise ValueError("beta_cdf needs integer a, b >= 1")
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    n = a + b - 1
    return min(1.0, sum(comb(n, k) * x**k * (1 - x) ** (n - k) for k in range(a, n + 1)))


class SequentialStopTracker:
    """Pending observations fold into the posterior on the 6-hour cadence."""

    def __init__(self, pilot: PilotConfig, *, last_update: datetime) -> None:
        if last_update.tzinfo is None:
            raise ValueError("last_update must be timezone-aware")
        self._pilot = pilot
        self._interval = timedelta(hours=pilot.update_interval_hours)
        self._last_update = last_update
        self._latest = last_update
        self.n = 0
        self.defects = 0
        self._pending: list[bool] = []

    @property
    def pending(self) -> int:
        return len(self._pending)

    def record(self, *, escaped_defect: bool, observed_at: datetime) -> None:
        """Queue one observation. Pre: aware time, not before the last fold or prior record."""
        if observed_at.tzinfo is None or observed_at < self._latest:
            raise ValueError("observations must be timezone-aware and non-decreasing")
        self._latest = observed_at
        self._pending.append(bool(escaped_defect))

    def maybe_update(self, now: datetime) -> bool:
        """Fold pending observations when a full interval has elapsed; True if folded."""
        if now - self._last_update < self._interval:
            return False
        self.n += len(self._pending)
        self.defects += sum(self._pending)
        self._pending.clear()
        self._last_update = now
        self._latest = max(self._latest, now)
        return True

    def p_rate_above_threshold(self) -> float:
        a = self._pilot.prior_alpha + self.defects
        b = self._pilot.prior_beta + self.n - self.defects
        return 1.0 - beta_cdf(self._pilot.max_escape_rate, a, b)

    def verdict(self) -> str:
        if self.n < self._pilot.min_samples:
            return "insufficient_data"
        above = self.p_rate_above_threshold()
        if above >= self._pilot.decision_probability:
            return "stop_revert"
        if 1.0 - above >= self._pilot.decision_probability:
            return "stop_adopt"
        return "continue"

    def snapshot(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "defects": self.defects,
            "pending": list(self._pending),
            "last_update": self._last_update.isoformat(),
            "latest": self._latest.isoformat(),
            "p_rate_above_threshold": self.p_rate_above_threshold(),
            "verdict": self.verdict(),
        }
