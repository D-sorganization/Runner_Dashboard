"""Contract tests for backend/opencode_catalog.py (#5082).

Satisfies the module-coverage invariant (tests/test_module_coverage_invariant.py),
which requires a tests/test_<module>.py file per backend module. Launcher and
inventory contracts live in tests/unit/test_opencode_lane_5082.py; these tests
cover catalog/breaker edges not exercised there.
"""

from __future__ import annotations

import pytest
from opencode_catalog import BreakerState, OpenCodeCatalog, QuotaCircuitBreaker

pytestmark = pytest.mark.unit


def test_visible_does_not_claim_half_open_probe() -> None:
    b = QuotaCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
    b.record_failure(now=0.0)
    assert b.visible(now=31.0) is True
    assert b.visible(now=31.0) is True  # still not claimed
    assert b.allow(now=31.0) is True  # the single probe is still available
    assert b.visible(now=31.5) is False  # probe now in flight


def test_record_success_resets_failure_count_below_threshold() -> None:
    b = QuotaCircuitBreaker(failure_threshold=3, cooldown_seconds=30.0)
    b.record_failure(now=0.0)
    b.record_failure(now=1.0)
    b.record_success(now=2.0)
    b.record_failure(now=3.0)
    b.record_failure(now=4.0)
    assert b.state(now=5.0) is BreakerState.CLOSED


def test_breakers_are_isolated_per_model() -> None:
    cat = OpenCodeCatalog(failure_threshold=1, cooldown_seconds=60.0)
    cat.register("a-1", state="active", ttl_seconds=1000, now=0.0)
    cat.register("b-1", state="active", ttl_seconds=1000, now=0.0)
    cat.record_failure("a-1", now=1.0)
    assert cat.allow("a-1", now=2.0) is False
    assert cat.allow("b-1", now=2.0) is True


def test_model_expires_at_exact_ttl_boundary() -> None:
    cat = OpenCodeCatalog()
    cat.register("a-1", state="active", ttl_seconds=100, now=0.0)
    assert cat.dispatchable(now=99.9) == ["a-1"]
    assert cat.dispatchable(now=100.0) == []


def test_whitespace_only_model_id_rejected() -> None:
    cat = OpenCodeCatalog()
    with pytest.raises(ValueError, match="model_id required"):
        cat.register("   ", state="active", ttl_seconds=10, now=0.0)
