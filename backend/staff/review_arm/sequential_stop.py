"""Bayesian sequential-stopping tracker and auto-revert for the review pilot (#4888)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import exp, lgamma, log
from pathlib import Path
from typing import Any

from staff.review_arm.playbook import PilotConfig

logger = logging.getLogger(__name__)
_STATE_VERSION = 1


def beta_cdf(x: float, a: int, b: int) -> float:
    """Log-space Beta(a, b) CDF for integer a, b >= 1. Long histories stay finite (#4890)."""
    if type(a) is not int or type(b) is not int or a < 1 or b < 1:
        raise ValueError("beta_cdf needs integer a, b >= 1")
    if x <= 0.0 or x >= 1.0:
        return 0.0 if x <= 0.0 else 1.0
    n = a + b - 1
    logs = [
        lgamma(n + 1) - lgamma(k + 1) - lgamma(n - k + 1) + k * log(x) + (n - k) * log(1.0 - x) for k in range(a, n + 1)
    ]
    peak = max(logs)
    return min(1.0, max(0.0, exp(peak) * sum(exp(term - peak) for term in logs)))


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


def _beta_quantile(p: float, a: int, b: int) -> float:
    """Beta(a, b) quantile by bisection on :func:`beta_cdf` (integer shape args)."""
    if not 0.0 < p < 1.0:
        raise ValueError("quantile probability must be in (0, 1)")
    lo, hi = 0.0, 1.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if beta_cdf(mid, a, b) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


@dataclass(frozen=True)
class PlaybookAutoRevertEvent:
    """Structured record of a Bayesian stop that turned the playbook back off."""

    reason: str
    posterior_mean: float
    credible_low: float
    credible_high: float
    samples: int
    defects: int
    triggering_prs: tuple[str, ...]
    timestamp: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "posterior_mean": self.posterior_mean,
            "credible_low": self.credible_low,
            "credible_high": self.credible_high,
            "samples": self.samples,
            "defects": self.defects,
            "triggering_prs": list(self.triggering_prs),
            "timestamp": self.timestamp,
        }


class SequentialStopEvaluator:
    """Post-merge escape tracker that atomically reverts the playbook on a posterior breach.

    Pre: ``last_update`` is timezone-aware. Post: once the stop rule fires,
    ``auto_reverted`` stays true -- including across restarts when ``state_path``
    is set -- so a persisted revert is never silently re-enabled by a fresh process.
    """

    def __init__(
        self,
        pilot: PilotConfig,
        *,
        last_update: datetime,
        alert_escape_rate: float | None = None,
        credible_interval: float = 0.95,
        state_path: Path | str | None = None,
    ) -> None:
        if not 0 < credible_interval < 1:
            raise ValueError("credible_interval must be in (0, 1)")
        self._pilot = pilot
        self._tracker = SequentialStopTracker(pilot, last_update=last_update)
        self._alert_escape_rate = pilot.max_escape_rate if alert_escape_rate is None else alert_escape_rate
        self._credible_interval = credible_interval
        self._state_path = Path(state_path) if state_path is not None else None
        self._pending_prs: list[str] = []
        self.auto_reverted = False
        self._event: PlaybookAutoRevertEvent | None = None
        if self._state_path is not None and self._state_path.exists():
            self._restore()

    def _p_above(self, threshold: float) -> float:
        a = self._pilot.prior_alpha + self._tracker.defects
        b = self._pilot.prior_beta + self._tracker.n - self._tracker.defects
        return 1.0 - beta_cdf(threshold, a, b)

    def record_outcome(self, *, escaped_defect: bool, observed_at: datetime, pr: str = "") -> None:
        """Queue one post-merge outcome; the posterior folds on the configured cadence."""
        self._tracker.record(escaped_defect=escaped_defect, observed_at=observed_at)
        self._pending_prs.append(pr)

    def update_and_check(self, now: datetime) -> PlaybookAutoRevertEvent | None:
        """Fold pending outcomes and revert once if the posterior stop rule fires."""
        if not self._tracker.maybe_update(now):
            return None
        folded = tuple(p for p in self._pending_prs if p)
        self._pending_prs.clear()
        if self.auto_reverted or self._tracker.verdict() != "stop_revert":
            return None
        a = self._pilot.prior_alpha + self._tracker.defects
        b = self._pilot.prior_beta + self._tracker.n - self._tracker.defects
        tail = (1.0 - self._credible_interval) / 2.0
        event = PlaybookAutoRevertEvent(
            reason="posterior_escape_rate_exceeded",
            posterior_mean=a / (a + b),
            credible_low=_beta_quantile(tail, a, b),
            credible_high=_beta_quantile(1.0 - tail, a, b),
            samples=self._tracker.n,
            defects=self._tracker.defects,
            triggering_prs=folded,
            timestamp=now.isoformat(),
        )
        self.auto_reverted = True
        self._event = event
        self._persist()
        return event

    def state(self) -> dict[str, Any]:
        tracker = self._tracker.snapshot()
        return {
            "auto_reverted": self.auto_reverted,
            "event": self._event.as_dict() if self._event is not None else None,
            "tracker": tracker,
            "p_above_alert": self._p_above(self._alert_escape_rate),
            "alert_escape_rate": self._alert_escape_rate,
            "credible_interval": self._credible_interval,
        }

    def _persist(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "version": _STATE_VERSION,
            "auto_reverted": self.auto_reverted,
            "event": self._event.as_dict() if self._event is not None else None,
        }
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self._state_path)

    def _restore(self) -> None:
        """Restore a persisted revert; an unreadable state file fails closed (stays off)."""
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
        except (OSError, ValueError):
            logger.warning("review playbook stop state unreadable at %s; keeping playbook reverted", self._state_path)
            self.auto_reverted = True
            return
        if payload.get("auto_reverted") is not True:
            return
        self.auto_reverted = True
        raw = payload.get("event")
        if isinstance(raw, dict):
            self._event = PlaybookAutoRevertEvent(
                reason=str(raw.get("reason") or ""),
                posterior_mean=float(raw.get("posterior_mean") or 0.0),
                credible_low=float(raw.get("credible_low") or 0.0),
                credible_high=float(raw.get("credible_high") or 0.0),
                samples=int(raw.get("samples") or 0),
                defects=int(raw.get("defects") or 0),
                triggering_prs=tuple(str(p) for p in raw.get("triggering_prs") or ()),
                timestamp=str(raw.get("timestamp") or ""),
            )
