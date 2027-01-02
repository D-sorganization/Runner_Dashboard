"""Harmonic tidal analysis of fleet PR traffic (stdlib only).

Oceanographers predict tides by least-squares fitting sinusoids at a fixed
set of astronomically known periods ("constituents"). Here the same method is
fitted to hourly PR-creation counts. The lunar M2 constituent is kept as a
null control: nothing in CI should follow the moon.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# name -> period in hours. S* are solar (clock-driven), W1 is the work week,
# M2 is the principal lunar semi-diurnal tide (12.4206 h), the control.
CONSTITUENTS: dict[str, float] = {
    "S1": 24.0,
    "S2": 12.0,
    "S3": 8.0,
    "W1": 168.0,
    "M2": 12.4206012,
}


@dataclass(frozen=True)
class Constituent:
    name: str
    period_h: float
    amplitude: float  # PRs/hour
    phase_h: float  # hour within the period (from series start) of the crest


@dataclass(frozen=True)
class TideFit:
    mean: float
    trend: float  # PRs/hour per hour
    constituents: tuple[Constituent, ...]
    coef: tuple[float, ...]
    periods: tuple[float, ...]

    def predict(self, t: float) -> float:
        return _dot(_row(t, self.periods), self.coef)


def _dot(a: list[float], b: tuple[float, ...] | list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _row(t: float, periods: tuple[float, ...]) -> list[float]:
    row = [1.0, t]
    for p in periods:
        w = 2.0 * math.pi * t / p
        row += [math.cos(w), math.sin(w)]
    return row


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting; raises on singular systems."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            raise ValueError("singular normal matrix: constituents not separable")
        m[col], m[piv] = m[piv], m[col]
        for r in range(col + 1, n):
            f = m[r][col] / m[col][col]
            for c in range(col, n + 1):
                m[r][c] -= f * m[col][c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][c] * x[c] for c in range(r + 1, n))) / m[r][r]
    return x


def fit(counts: list[float], constituents: dict[str, float] | None = None) -> TideFit:
    """Least-squares fit of mean + linear trend + sinusoidal constituents."""
    cons = constituents or CONSTITUENTS
    periods = tuple(cons.values())
    k = 2 + 2 * len(periods)
    if len(counts) < k:
        raise ValueError(f"need at least {k} samples, got {len(counts)}")
    ata = [[0.0] * k for _ in range(k)]
    atb = [0.0] * k
    for t, y in enumerate(counts):
        r = _row(float(t), periods)
        for i in range(k):
            atb[i] += r[i] * y
            for j in range(k):
                ata[i][j] += r[i] * r[j]
    coef = _solve(ata, atb)
    out = []
    for idx, (name, p) in enumerate(cons.items()):
        a, b = coef[2 + 2 * idx], coef[3 + 2 * idx]
        amp = math.hypot(a, b)
        phase = (math.atan2(b, a) / (2 * math.pi) * p) % p
        out.append(Constituent(name, p, amp, phase))
    return TideFit(coef[0], coef[1], tuple(out), tuple(coef), periods)


def rmse(pred: list[float], obs: list[float]) -> float:
    return math.sqrt(sum((p - o) ** 2 for p, o in zip(pred, obs, strict=True)) / len(obs))


def skill(counts: list[float], train_frac: float = 0.75) -> dict[str, float]:
    """Hold-out forecast skill of the tide model vs. naive baselines.

    Returns RMSEs and the skill score 1 - rmse_tide / rmse_baseline for the
    climatological mean and a seasonal-naive "same hour yesterday" forecast.
    """
    split = int(len(counts) * train_frac)
    train, test = counts[:split], counts[split:]
    model = fit(train)
    tide = [max(0.0, model.predict(float(t))) for t in range(split, len(counts))]
    mean = sum(train) / len(train)
    clim = [mean] * len(test)
    naive = [counts[t - 24] for t in range(split, len(counts))]
    r_tide, r_clim, r_naive = rmse(tide, test), rmse(clim, test), rmse(naive, test)
    return {
        "rmse_tide": r_tide,
        "rmse_mean": r_clim,
        "rmse_yesterday": r_naive,
        "skill_vs_mean": 1 - r_tide / r_clim if r_clim else 0.0,
        "skill_vs_yesterday": 1 - r_tide / r_naive if r_naive else 0.0,
    }


def rayleigh_hours(p1: float, p2: float) -> float:
    """Record length needed to separate two constituents (Rayleigh criterion)."""
    return 1.0 / abs(1.0 / p1 - 1.0 / p2)
