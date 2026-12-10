"""18-24 lane target, reviewer-first reservation, refill-host auto-refill (#5102)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from coordination.default_host_aliases import DEFAULT_REFILL_HOST
from coordination.lane_target import (
    LANE_TARGET_MAX,
    LANE_TARGET_MIN,
    REFILL_HOST,
    REVIEWER_RESERVE,
    lane_admission,
    lane_target_payload,
    lane_target_status,
    plan_refill,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
INVENTORY = REPO_ROOT / "scripts" / "fleet-cli-inventory.ps1"
PWSH = shutil.which("pwsh") or shutil.which("powershell")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="PowerShell not available on this host")


def test_target_constants_are_18_to_24_with_reviewer_reserve() -> None:
    assert (LANE_TARGET_MIN, LANE_TARGET_MAX) == (18, 24)
    assert 0 < REVIEWER_RESERVE < LANE_TARGET_MAX - LANE_TARGET_MIN + 1
    assert REFILL_HOST == DEFAULT_REFILL_HOST


@pytest.mark.parametrize(
    ("active", "status", "deficit", "excess", "headroom"),
    [
        (0, "below_minimum", 18, 0, 24),
        (17, "below_minimum", 1, 0, 7),
        (18, "in_target", 0, 0, 6),
        (24, "in_target", 0, 0, 0),
        (25, "over_maximum", 0, 1, 0),
    ],
)
def test_lane_target_status_bands(active: int, status: str, deficit: int, excess: int, headroom: int) -> None:
    result = lane_target_status(active)
    assert (result.status, result.deficit, result.excess, result.headroom) == (status, deficit, excess, headroom)
    assert (result.minimum, result.maximum, result.active) == (18, 24, active)


def test_lane_target_status_rejects_negative_active() -> None:
    with pytest.raises(ValueError, match="active"):
        lane_target_status(-1)


@pytest.mark.parametrize(
    ("active", "role", "allowed", "reason"),
    [
        (19, "implementer", True, "ok"),
        (20, "implementer", False, "reviewer_first_reservation"),
        (20, "reviewer", True, "ok"),
        (23, " Reviewer ", True, "ok"),
        (24, "reviewer", False, "over_target_max"),
        (24, "implementer", False, "over_target_max"),
        (25, "reviewer", False, "over_target_max"),
    ],
)
def test_reviewer_first_reservation(active: int, role: str, allowed: bool, reason: str) -> None:
    verdict = lane_admission(active, role=role)
    assert (verdict.allowed, verdict.reason) == (allowed, reason)
    assert verdict.effective_max == (24 if role.strip().lower() == "reviewer" else 20)


@pytest.mark.parametrize(
    ("active", "online", "free", "to_start", "reason"),
    [
        (12, True, 10, 6, "below_target_refill"),
        (12, True, 2, 2, "below_target_refill"),
        (12, False, 10, 0, "refill_offline"),
        (18, True, 10, 0, "at_or_above_minimum"),
        (30, True, 10, 0, "at_or_above_minimum"),
        (12, True, 0, 0, "refill_at_capacity"),
    ],
)
def test_refill_plan(active: int, online: bool, free: int, to_start: int, reason: str) -> None:
    plan = plan_refill(active, refill_online=online, refill_free_slots=free)
    assert (plan.host, plan.to_start, plan.reason) == (REFILL_HOST, to_start, reason)
    assert plan.deficit == max(0, LANE_TARGET_MIN - active)


def test_refill_contract_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError, match="host"):
        plan_refill(1, host="desk", refill_online=True, refill_free_slots=1)
    with pytest.raises(ValueError, match="refill_free_slots"):
        plan_refill(1, refill_online=True, refill_free_slots=-1)
    with pytest.raises(ValueError, match="active"):
        plan_refill(-1, refill_online=True, refill_free_slots=1)


def test_inventory_payload_combines_all_three_rules() -> None:
    payload = lane_target_payload(12, refill_online=True, refill_free_slots=10)
    assert payload["lane_target"] == {
        "min": 18,
        "max": 24,
        "active": 12,
        "status": "below_minimum",
        "deficit": 6,
        "excess": 0,
        "headroom": 12,
    }
    assert payload["reviewer_reservation"] == {
        "reserve": REVIEWER_RESERVE,
        "implementer_max": 20,
        "reviewer_max": 24,
        "reviewer_first_threshold": 20,
    }
    assert payload["refill"]["to_start"] == 6
    assert payload["refill"]["host"] == REFILL_HOST


def test_fleet_cli_inventory_script_declares_lane_target() -> None:
    text = INVENTORY.read_text(encoding="utf-8")
    assert re.search(r"\[int\]\$LaneTargetMin\s*=\s*18", text)
    assert re.search(r"\[int\]\$LaneTargetMax\s*=\s*24", text)
    assert "lane_target" in text
    assert "Get-FleetCliLaneTarget" in text


@needs_pwsh
def test_fleet_cli_inventory_lane_target_function_matches_python() -> None:
    assert PWSH is not None
    command = (
        f". '{INVENTORY.as_posix()}'; "
        "Get-FleetCliLaneTarget -Active 12 -RefillHostOnline $true -RefillFreeSlots 10 | ConvertTo-Json -Compress"
    )
    done = subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-Command", command], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout.strip().splitlines()[-1])
    assert payload["status"] == "below_minimum"
    assert payload["deficit"] == 6
    assert payload["reviewer_first_threshold"] == 20
    assert payload["refill"]["to_start"] == 6
