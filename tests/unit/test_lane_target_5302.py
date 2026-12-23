"""Observed-state refill with e2e vacancy priority (#5302, panel th_05d640687afb change 2).

The refill decision must read the live lane inventory and observed vacancies instead of
only caller-supplied counters, and vacancies reserved for end-to-end validation lanes
get launch priority. Pure-policy slice in ``coordination.lane_target``; the
counter-level ``plan_refill`` (#5102) stays the delegation target.
"""

from __future__ import annotations

import dataclasses
import math

import pytest
from coordination.lane_target import (
    E2E_VACANCY_KINDS,
    FREEING_LANE_STATUSES,
    LANE_TARGET_MIN,
    REFILL_HOST,
    ObservedRefillPlan,
    observed_refill_payload,
    plan_observed_refill,
)

pytestmark = pytest.mark.unit


def _lanes(*statuses: str) -> list[dict[str, object]]:
    return [{"status": status} for status in statuses]


def _vacancies(*specs: tuple[str, str, int]) -> list[dict[str, object]]:
    return [{"host": host, "kind": kind, "free_slots": slots} for host, kind, slots in specs]


def test_observed_vocabulary_is_grounded_in_the_repo() -> None:
    # Lane statuses come from activity_sessions.SessionStatus; only terminal/aged-out
    # rows free a slot, so refill must not count them as active.
    assert FREEING_LANE_STATUSES == frozenset({"stale", "ended"})
    assert E2E_VACANCY_KINDS == frozenset({"e2e", "end-to-end"})


def test_active_count_is_derived_from_live_inventory_not_a_counter() -> None:
    lanes = _lanes(*(["live"] * 12 + ["ended"] * 6 + ["stale"]))
    plan = plan_observed_refill(lanes, _vacancies((REFILL_HOST, "implementer", 10)))
    assert plan.lanes_observed == 19
    assert plan.active_lanes == 12
    assert plan.refill.active == 12
    assert plan.refill.deficit == LANE_TARGET_MIN - 12
    assert plan.refill.to_start == 6
    assert plan.refill.reason == "below_target_refill"
    assert len(plan.launch_kinds) == plan.refill.to_start


def test_unknown_lane_status_fails_closed_to_occupying() -> None:
    plan = plan_observed_refill(_lanes(*(["live"] * 17 + ["weird-status"])), [])
    assert plan.active_lanes == 18
    assert plan.refill.to_start == 0
    assert plan.refill.reason == "at_or_above_minimum"


def test_refill_host_online_comes_from_observed_vacancy_records() -> None:
    # Vacancy observed on another host says nothing about the refill host.
    plan = plan_observed_refill(_lanes(*(["live"] * 10)), _vacancies(("desk", "implementer", 5)))
    assert plan.refill.reason == "refill_offline"
    assert plan.refill.online is False
    assert plan.refill.to_start == 0
    assert plan.launch_kinds == ()


def test_zero_slot_vacancy_record_still_proves_the_host_reported() -> None:
    plan = plan_observed_refill(_lanes(*(["live"] * 10)), _vacancies((REFILL_HOST, "e2e", 0)))
    assert plan.refill.online is True
    assert plan.refill.reason == "refill_at_capacity"


def test_e2e_vacancies_get_launch_priority() -> None:
    lanes = _lanes(*(["live"] * 15))  # deficit 3
    vacancies = _vacancies(
        (REFILL_HOST, "implementer", 4),
        (REFILL_HOST, "e2e", 1),
        (REFILL_HOST, "reviewer", 2),
    )
    plan = plan_observed_refill(lanes, vacancies)
    assert plan.refill.to_start == 3
    # The single e2e slot leads, then remaining slots in input order.
    assert plan.launch_kinds == ("e2e", "implementer", "implementer")
    assert plan.e2e_free_slots == 1


def test_end_to_end_alias_and_case_folding_count_as_e2e() -> None:
    lanes = _lanes(*(["live"] * 16))  # deficit 2
    vacancies = _vacancies(
        (REFILL_HOST, "Implementer", 3),
        (REFILL_HOST, " End-to-End ", 2),
    )
    plan = plan_observed_refill(lanes, vacancies)
    assert plan.launch_kinds == ("end-to-end", "end-to-end")
    assert plan.e2e_free_slots == 2


def test_vacancies_off_the_refill_host_never_enter_the_launch_queue() -> None:
    lanes = _lanes(*(["live"] * 10))  # deficit 8
    vacancies = _vacancies(
        ("desk", "e2e", 4),
        (REFILL_HOST, "implementer", 3),
    )
    plan = plan_observed_refill(lanes, vacancies)
    assert plan.refill.free_slots == 3
    assert plan.refill.to_start == 3
    assert plan.launch_kinds == ("implementer", "implementer", "implementer")
    assert plan.vacancies_observed == 1


def test_launch_queue_never_exceeds_the_deficit() -> None:
    lanes = _lanes(*(["live"] * 17))  # deficit 1
    vacancies = _vacancies((REFILL_HOST, "e2e", 9))
    plan = plan_observed_refill(lanes, vacancies)
    assert plan.refill.to_start == 1
    assert plan.launch_kinds == ("e2e",)
    assert plan.e2e_free_slots == 9


@pytest.mark.parametrize(
    ("lanes", "vacancies", "needle"),
    [
        (["live"], [], "lane inventory row"),
        ([[{"status": "live"}]], [], "lane inventory row"),
        ([{"status": True}], [], "lane status"),
        ([{"status": ""}], [], "lane status"),
        ([{"status": 3}], [], "lane status"),
        ([], [["host", REFILL_HOST]], "vacancy row"),
        ([], [{"host": "", "kind": "e2e", "free_slots": 1}], "vacancy host"),
        ([], [{"host": REFILL_HOST, "kind": "", "free_slots": 1}], "vacancy kind"),
        ([], [{"host": REFILL_HOST, "kind": 5, "free_slots": 1}], "vacancy kind"),
        ([], [{"host": REFILL_HOST, "kind": "e2e", "free_slots": True}], "free_slots"),
        ([], [{"host": REFILL_HOST, "kind": "e2e", "free_slots": 1.5}], "free_slots"),
        ([], [{"host": REFILL_HOST, "kind": "e2e", "free_slots": float("nan")}], "free_slots"),
        ([], [{"host": REFILL_HOST, "kind": "e2e", "free_slots": float("inf")}], "free_slots"),
        ([], [{"host": REFILL_HOST, "kind": "e2e", "free_slots": -1}], "free_slots"),
    ],
)
def test_contract_rejects_malformed_observations(lanes: object, vacancies: object, needle: str) -> None:
    with pytest.raises(ValueError, match=needle):
        plan_observed_refill(lanes, vacancies)  # type: ignore[arg-type]


def test_refill_host_guard_matches_plan_refill() -> None:
    with pytest.raises(ValueError, match="host"):
        plan_observed_refill(_lanes("live"), [], host="desk")


def test_generator_inputs_are_consumed_exactly_once() -> None:
    lanes = iter(_lanes(*(["live"] * 10)))
    vacancies = iter(_vacancies((REFILL_HOST, "e2e", 4)))
    plan = plan_observed_refill(lanes, vacancies)
    assert plan.lanes_observed == 10
    assert plan.refill.to_start == 4
    assert plan.launch_kinds == ("e2e",) * 4


def test_observed_payload_is_json_ready_and_delegates_counters() -> None:
    import json

    lanes = _lanes(*(["live"] * 15))
    vacancies = _vacancies((REFILL_HOST, "implementer", 4), (REFILL_HOST, "e2e", 1))
    payload = observed_refill_payload(lanes, vacancies)
    assert json.loads(json.dumps(payload)) == payload
    assert payload["observed"] == {"lanes": 15, "active_lanes": 15, "vacancies": 2}
    assert payload["lane_target"]["active"] == 15
    assert payload["refill"]["to_start"] == 3
    assert payload["refill"]["launch_kinds"] == ["e2e", "implementer", "implementer"]
    assert payload["refill"]["e2e_free_slots"] == 1


def test_plan_is_frozen_and_recomputes_from_the_observations_it_is_given() -> None:
    lanes = _lanes(*(["live"] * 10))
    vacancies = _vacancies((REFILL_HOST, "e2e", 2))
    first = plan_observed_refill(lanes, vacancies)
    assert isinstance(first, ObservedRefillPlan)
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.active_lanes = 99  # type: ignore[misc]
    # A fresh observation that now shows the lanes as ended changes the verdict.
    lanes2 = _lanes(*(["ended"] * 10))
    second = plan_observed_refill(lanes2, vacancies)
    assert second.active_lanes == 0
    assert second.refill.deficit == LANE_TARGET_MIN
    assert second.launch_kinds == ("e2e", "e2e")


def test_float_nan_free_slots_is_not_coerced_into_an_int_slot_count() -> None:
    # Guards against ``int(nan)`` style coercion paths ever entering this policy.
    with pytest.raises(ValueError, match="free_slots"):
        plan_observed_refill(_lanes("live"), [{"host": REFILL_HOST, "kind": "e2e", "free_slots": math.nan}])
