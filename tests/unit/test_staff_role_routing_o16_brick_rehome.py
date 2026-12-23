"""O16 (owner decision 2026-12-22, RM#3303): rehome fleet-critic + maintenance to the desk host.

The overload host (``node-c``) stays at zero lanes/runners for the owner's
desktop use. The desk host is ``hub-a``, the desk fallback host. Both roles'
schedule homes must be hub-a,
the fleet routing validator must accept that, and the remaining offload roles
(night-watch, pr-remediator) must stay off both the desk host and the overload
source host.
"""

from __future__ import annotations

import pytest

from staff import role_routing_config as rrc

pytestmark = pytest.mark.unit


def test_o16_roles_home_on_desk_host() -> None:
    placements = rrc.load_reference_schedule_placements()
    desk = rrc.desk_fallback_host()
    assert placements["fleet-critic"] == desk
    assert placements["maintenance"] == desk


def test_o16_roles_listed_as_desk_home_roles() -> None:
    desk_home = rrc.desk_home_roles()
    assert "fleet-critic" in desk_home
    assert "maintenance" in desk_home


def test_o16_roles_not_on_worker_or_overload_hosts() -> None:
    placements = rrc.load_reference_schedule_placements()
    overload = rrc.overload_source_host()
    for role in ("fleet-critic", "maintenance"):
        assert placements[role] != overload
        assert placements[role] not in rrc.worker_schedule_hosts()


def test_other_offload_roles_stay_off_desk() -> None:
    placements = rrc.load_reference_schedule_placements()
    desk = rrc.desk_fallback_host()
    overload = rrc.overload_source_host()
    for role in ("night-watch", "pr-remediator"):
        assert placements[role] != desk
        assert placements[role] != overload
        assert placements[role] in rrc.worker_schedule_hosts() - {overload}


def test_validate_fleet_routing_policy_passes_with_o16_homes() -> None:
    assert rrc.validate_fleet_routing_policy() == []


def test_validate_flags_desk_home_role_placed_on_worker_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin #5281 B1(a): desk-home branch must reject an off-desk home.

    fleet-critic is also an offload role, but the offload loop skips
    desk-home roles, so only the desk-home check can flag this.
    """
    placements = dict(rrc.load_reference_schedule_placements())
    worker = sorted(rrc.worker_schedule_hosts() - {rrc.overload_source_host()})[0]
    placements["fleet-critic"] = worker
    monkeypatch.setattr(rrc, "load_reference_schedule_placements", lambda: dict(placements))
    problems = rrc.validate_fleet_routing_policy()
    assert any("fleet-critic" in p and "must schedule on desk host" in p for p in problems), problems


def test_validate_flags_desk_home_role_missing_from_placements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin #5281 B1(b): desk-home branch must flag a role with no home."""
    placements = dict(rrc.load_reference_schedule_placements())
    del placements["maintenance"]
    monkeypatch.setattr(rrc, "load_reference_schedule_placements", lambda: dict(placements))
    problems = rrc.validate_fleet_routing_policy()
    assert any("maintenance" in p and "missing schedule home" in p for p in problems), problems
