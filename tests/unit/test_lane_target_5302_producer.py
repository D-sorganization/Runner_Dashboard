"""Observed-state producer for refill (#5302 remainder after #5315/#5335).

``derive_observed_state`` turns authoritative session rows (the
``activity_sessions.SessionSummary`` ``node``/``status`` vocabulary) and
per-host/kind capacity rows into the lane/vacancy rows ``plan_observed_refill``
consumes, so no caller hand-counts slots. Capacity ``free_slots`` is always
recomputed as ``total_slots - occupied_slots``; forged rows (occupied over
total, duplicate host/kind capacity, bool/NaN/non-int slots) fail closed.
"""

from __future__ import annotations

import pytest
from coordination.lane_target import (
    REFILL_HOST,
    derive_observed_state,
    plan_observed_refill,
    planned_observed_state_payload,
)

pytestmark = pytest.mark.unit


def _sessions() -> list[dict[str, object]]:
    return [{"node": REFILL_HOST, "status": "live"}] * 15 + [{"node": "desk", "status": "ended"}]


def _capacity() -> list[dict[str, object]]:
    return [
        {"host": REFILL_HOST, "kind": "implementer", "total_slots": 6, "occupied_slots": 2},
        {"host": REFILL_HOST, "kind": "e2e", "total_slots": 3, "occupied_slots": 2},
        {"host": "desk", "kind": "e2e", "total_slots": 9, "occupied_slots": 0},
    ]


def test_derive_observed_state_recomputes_free_slots_and_lane_hosts() -> None:
    state = derive_observed_state(_sessions(), _capacity())
    assert state.lanes[0] == {"status": "live", "host": REFILL_HOST}
    assert state.lanes[-1] == {"status": "ended", "host": "desk"}
    assert {"host": REFILL_HOST, "kind": "implementer", "free_slots": 4} in state.vacancies
    assert {"host": REFILL_HOST, "kind": "e2e", "free_slots": 1} in state.vacancies


def test_producer_plan_matches_direct_policy_on_derived_vacancies() -> None:
    state = derive_observed_state(_sessions(), _capacity())
    direct = plan_observed_refill(state.lanes, state.vacancies)
    payload = planned_observed_state_payload(state)
    assert direct.active_lanes == 15
    assert direct.refill.to_start == 3
    assert direct.launch_kinds == ("e2e", "implementer", "implementer")
    assert payload["refill"]["launch_kinds"] == list(direct.launch_kinds)
    assert payload["observed"]["active_lanes"] == 15


@pytest.mark.parametrize(
    ("sessions", "capacity", "needle"),
    [
        ([{"node": "", "status": "live"}], [], "session node"),
        ([{"node": "desk", "status": True}], [], "session status"),
        ([{"node": "desk", "status": "  "}], [], "session status"),
        ("not-rows", [], "session row"),
        ([], "not-rows", "capacity row"),
        ([], [{"host": "", "kind": "e2e", "total_slots": 1, "occupied_slots": 0}], "capacity host"),
        ([], [{"host": "desk", "kind": 3, "total_slots": 1, "occupied_slots": 0}], "capacity kind"),
        ([], [{"host": "desk", "kind": "e2e", "total_slots": True, "occupied_slots": 0}], "total_slots"),
        ([], [{"host": "desk", "kind": "e2e", "total_slots": 1.5, "occupied_slots": 0}], "total_slots"),
        ([], [{"host": "desk", "kind": "e2e", "total_slots": float("nan"), "occupied_slots": 0}], "total_slots"),
        ([], [{"host": "desk", "kind": "e2e", "total_slots": 2, "occupied_slots": float("inf")}], "occupied_slots"),
        ([], [{"host": "desk", "kind": "e2e", "total_slots": 2, "occupied_slots": -1}], "occupied_slots"),
        (
            [],
            [{"host": "desk", "kind": "e2e", "total_slots": 1, "occupied_slots": 2}],
            "occupied_slots exceeds total_slots",
        ),
        (
            [],
            [
                {"host": "desk", "kind": "e2e", "total_slots": 2, "occupied_slots": 0},
                {"host": "DESK", "kind": "E2E", "total_slots": 2, "occupied_slots": 0},
            ],
            "duplicate capacity",
        ),
    ],
)
def test_producer_rejects_forged_or_malformed_rows(sessions: object, capacity: object, needle: str) -> None:
    with pytest.raises(ValueError, match=needle):
        derive_observed_state(sessions, capacity)  # type: ignore[arg-type]


def test_forged_vacancy_record_is_recomputed_not_trusted() -> None:
    # A row claiming free_slots directly is ignored; only total-occupied counts,
    # so forging free_slots=99 cannot inflate the launch queue.
    state = derive_observed_state(
        [], [{"host": REFILL_HOST, "kind": "e2e", "total_slots": 1, "occupied_slots": 1, "free_slots": 99}]
    )
    assert state.vacancies == ({"host": REFILL_HOST, "kind": "e2e", "free_slots": 0},)
