"""Contract decisions for the event-driven auto-arm worker (#4919)."""

from __future__ import annotations

import pytest
from auto_arm_contract import (
    RECONCILE_MAX_S,
    RECONCILE_MIN_S,
    AutoArmContractError,
    canary_allows,
    private_host_blocked,
    reconcile_interval_s,
)
from private_topology_guard import _BLOCKED_HOSTNAME_TOKENS


def test_reconcile_interval_rejects_values_outside_ten_to_fifteen_minutes() -> None:
    assert reconcile_interval_s({}) == 720
    assert RECONCILE_MIN_S <= reconcile_interval_s({"AUTO_ARM_RECONCILE_INTERVAL_S": "600"}) <= RECONCILE_MAX_S
    with pytest.raises(AutoArmContractError):
        reconcile_interval_s({"AUTO_ARM_RECONCILE_INTERVAL_S": "60"})


def test_empty_canary_allows_nothing_and_private_hosts_are_excluded() -> None:
    host = min(_BLOCKED_HOSTNAME_TOKENS)
    assert canary_allows("D-sorganization/Runner_Dashboard", {}) is False
    assert private_host_blocked(f"D-sorganization/{host}", "hub-a") is True
    assert private_host_blocked("D-sorganization/Runner_Dashboard", host) is True
    env = {"AUTO_ARM_CANARY_REPOS": f"{host},Runner_Dashboard"}
    assert canary_allows(f"D-sorganization/{host}", env) is False
    assert canary_allows("D-sorganization/Runner_Dashboard", env) is True
