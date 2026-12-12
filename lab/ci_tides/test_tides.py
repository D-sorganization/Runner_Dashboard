"""Tests for the CI tides lab experiment (synthetic signals with known answers)."""

from __future__ import annotations

import math
import random

import pytest

from lab.ci_tides.record import bin_hourly
from lab.ci_tides.tides import CONSTITUENTS, fit, rayleigh_hours, skill


def _synthetic(n: int = 24 * 60, amp_s1: float = 3.0, crest_h: float = 15.0) -> list[float]:
    return [5.0 + amp_s1 * math.cos(2 * math.pi * (t - crest_h) / 24.0) for t in range(n)]


def test_fit_recovers_known_diurnal_tide() -> None:
    model = fit(_synthetic())
    s1 = next(c for c in model.constituents if c.name == "S1")
    assert s1.amplitude == pytest.approx(3.0, abs=1e-6)
    assert s1.phase_h == pytest.approx(15.0, abs=1e-6)
    assert model.mean == pytest.approx(5.0, abs=1e-6)


def test_lunar_control_is_null_on_solar_signal() -> None:
    model = fit(_synthetic())
    m2 = next(c for c in model.constituents if c.name == "M2")
    assert m2.amplitude < 1e-6


def test_skill_positive_on_noisy_tide() -> None:
    rng = random.Random(7)
    series = [max(0.0, v + rng.gauss(0, 1.0)) for v in _synthetic()]
    s = skill(series)
    assert s["skill_vs_mean"] > 0.5
    assert s["skill_vs_yesterday"] > 0.0


def test_fit_rejects_too_short_series() -> None:
    with pytest.raises(ValueError):
        fit([1.0, 2.0, 3.0])


def test_rayleigh_m2_s2_needs_about_15_days() -> None:
    hours = rayleigh_hours(CONSTITUENTS["S2"], CONSTITUENTS["M2"])
    assert 354 < hours < 356


def test_bin_hourly_contiguous() -> None:
    out = bin_hourly(["2026-01-01T00:10:00Z", "2026-01-01T00:50:00Z", "2026-01-01T03:00:00Z"])
    assert out["counts"] == [2, 0, 0, 1]
    assert str(out["start"]).startswith("2026-01-01T00:00:00")
