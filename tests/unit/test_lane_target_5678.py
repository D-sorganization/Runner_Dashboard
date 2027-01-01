"""Model-tier routing for auto-refill (#5678): cheap by default, premium only on explicit complex work."""

from __future__ import annotations

import pytest
from coordination.lane_target import (
    REFILL_HOST,
    annotate_premium_lanes,
    is_premium_tier,
    lane_target_payload,
    lane_target_status,
    observed_refill_payload,
    plan_observed_refill,
    plan_refill,
    resolve_refill_model_tier,
)

pytestmark = pytest.mark.unit


def test_refill_defaults_to_cheap_routine_tier() -> None:
    plan = plan_refill(12, refill_online=True, refill_free_slots=10)
    assert plan.model_tier == "routine"
    assert plan.is_premium is False
    assert plan.complex_work is False
    assert resolve_refill_model_tier() == "routine"


def test_premium_tier_requires_explicit_complex_work_lane() -> None:
    assert resolve_refill_model_tier(complex_work=True) == "complex"
    assert resolve_refill_model_tier(complex_work=True, model_tier="complex") == "complex"
    assert is_premium_tier("complex") is True
    assert is_premium_tier("routine") is False
    plan = plan_refill(12, refill_online=True, refill_free_slots=10, complex_work=True)
    assert (plan.model_tier, plan.is_premium, plan.complex_work) == ("complex", True, True)
    with pytest.raises(ValueError, match="complex"):
        resolve_refill_model_tier(model_tier="complex")
    with pytest.raises(ValueError, match="complex"):
        plan_refill(12, refill_online=True, refill_free_slots=10, model_tier="complex")


def test_explicit_non_premium_tier_is_preserved() -> None:
    assert resolve_refill_model_tier(model_tier="standard") == "standard"
    plan = plan_refill(12, refill_online=True, refill_free_slots=10, model_tier="routine")
    assert plan.is_premium is False


@pytest.mark.parametrize(
    "bad_tier", [True, 1, 1.5, float("nan"), float("inf"), ["complex"], "", "premium", "Complex X"]
)
def test_refill_tier_rejects_wrong_type_and_unknown(bad_tier: object) -> None:
    with pytest.raises(ValueError, match="model_tier"):
        resolve_refill_model_tier(model_tier=bad_tier)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_flag", [1, 0, "true", float("nan"), None])
def test_complex_work_must_be_real_bool(bad_flag: object) -> None:
    with pytest.raises(ValueError, match="complex_work"):
        resolve_refill_model_tier(complex_work=bad_flag)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_active", [True, 1.0, float("nan"), float("inf"), -1, "12", None])
def test_lane_counts_reject_bool_float_nan_inf_and_out_of_range(bad_active: object) -> None:
    with pytest.raises(ValueError, match="active"):
        lane_target_status(bad_active)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="active"):
        plan_refill(bad_active, refill_online=True, refill_free_slots=1)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_online", [1, 0, "yes", None])
def test_refill_online_must_be_real_bool(bad_online: object) -> None:
    with pytest.raises(ValueError, match="refill_online"):
        plan_refill(1, refill_online=bad_online, refill_free_slots=1)  # type: ignore[arg-type]


def test_payloads_expose_premium_flag_for_the_tile() -> None:
    cheap = lane_target_payload(12, refill_online=True, refill_free_slots=10)
    assert cheap["refill"]["model_tier"] == "routine"
    assert cheap["refill"]["is_premium"] is False
    assert cheap["refill"]["premium_lane"] is False

    premium = lane_target_payload(12, refill_online=True, refill_free_slots=10, complex_work=True)
    assert premium["refill"]["model_tier"] == "complex"
    assert premium["refill"]["is_premium"] is True
    assert premium["refill"]["premium_lane"] is True

    lanes = [{"status": "live", "host": REFILL_HOST}]
    vacancies = [{"host": REFILL_HOST, "kind": "e2e", "free_slots": 4}]
    observed = observed_refill_payload(lanes, vacancies, complex_work=True)
    assert observed["refill"]["is_premium"] is True
    plan = plan_observed_refill(lanes, vacancies, model_tier="standard")
    assert plan.refill.model_tier == "standard"


def test_annotate_premium_lanes_flags_tier_without_mutating_input() -> None:
    lanes = [
        {"status": "live", "model_tier": "routine"},
        {"status": "live", "model_tier": "complex", "complex_work": True},
        {"status": "live"},
        {"status": "live", "model_tier": "complex"},
    ]
    annotated = annotate_premium_lanes(lanes)
    assert [row["is_premium"] for row in annotated] == [False, True, False, True]
    assert [row["premium_lane"] for row in annotated] == [False, True, False, True]
    assert all("is_premium" not in row for row in lanes)


@pytest.mark.parametrize(
    "bad_row",
    [
        {"status": "live", "model_tier": True},
        {"status": "live", "model_tier": "premium"},
        {"status": "live", "complex_work": 1},
        {"status": "live", "complex_work": float("nan")},
    ],
)
def test_annotate_premium_lanes_rejects_malformed_rows(bad_row: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        annotate_premium_lanes([bad_row])
