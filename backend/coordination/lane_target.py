"""18-24 lane target, reviewer-first reservation, and Brick auto-refill (#5102).

Pure policy for the fleet CLI inventory: keep active lanes inside an 18-24
band, reserve the top slots for reviewers so review capacity is never starved
by implementers, and refill from Brick (host ``brick``) when below the floor.
"""

from __future__ import annotations

from dataclasses import dataclass

LANE_TARGET_MIN = 18
LANE_TARGET_MAX = 24
REVIEWER_RESERVE = 4
BRICK_HOST = "brick"
_REVIEWER_ROLES = frozenset({"reviewer", "review"})


def _require_non_negative(name: str, value: int) -> None:
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")


@dataclass(frozen=True)
class LaneTargetStatus:
    active: int
    minimum: int
    maximum: int
    status: str
    deficit: int
    excess: int
    headroom: int


@dataclass(frozen=True)
class LaneAdmission:
    allowed: bool
    reason: str
    active: int
    effective_max: int
    reviewer_reserve: int
    is_reviewer: bool


@dataclass(frozen=True)
class BrickRefillPlan:
    host: str
    active: int
    deficit: int
    to_start: int
    reason: str
    online: bool
    free_slots: int


def lane_target_status(active: int) -> LaneTargetStatus:
    """Band status for ``active`` lanes. Precondition: ``active >= 0``."""
    _require_non_negative("active", active)
    if active < LANE_TARGET_MIN:
        status = "below_minimum"
    elif active > LANE_TARGET_MAX:
        status = "over_maximum"
    else:
        status = "in_target"
    return LaneTargetStatus(
        active=active,
        minimum=LANE_TARGET_MIN,
        maximum=LANE_TARGET_MAX,
        status=status,
        deficit=max(0, LANE_TARGET_MIN - active),
        excess=max(0, active - LANE_TARGET_MAX),
        headroom=max(0, LANE_TARGET_MAX - active),
    )


def _is_reviewer(role: str) -> bool:
    return role.strip().lower() in _REVIEWER_ROLES


def lane_admission(active: int, *, role: str = "implementer") -> LaneAdmission:
    """Reviewer-first admission: implementers stop at ``max - reserve``; reviewers may use the reserved slots."""
    _require_non_negative("active", active)
    reviewer = _is_reviewer(role)
    effective_max = LANE_TARGET_MAX if reviewer else LANE_TARGET_MAX - REVIEWER_RESERVE
    if active >= LANE_TARGET_MAX:
        reason = "over_target_max"
    elif not reviewer and active >= effective_max:
        reason = "reviewer_first_reservation"
    else:
        reason = "ok"
    return LaneAdmission(
        allowed=reason == "ok",
        reason=reason,
        active=active,
        effective_max=effective_max,
        reviewer_reserve=REVIEWER_RESERVE,
        is_reviewer=reviewer,
    )


def plan_brick_refill(
    active: int, *, host: str = BRICK_HOST, brick_online: bool, brick_free_slots: int
) -> BrickRefillPlan:
    """Brick auto-refill: start only enough lanes on Brick to reach the 18 floor, never above free slots."""
    _require_non_negative("active", active)
    _require_non_negative("brick_free_slots", brick_free_slots)
    if host.strip().lower() != BRICK_HOST:
        raise ValueError(f"host must be {BRICK_HOST!r} for Brick auto-refill, got {host!r}")
    deficit = max(0, LANE_TARGET_MIN - active)
    if deficit == 0:
        reason, to_start = "at_or_above_minimum", 0
    elif not brick_online:
        reason, to_start = "brick_offline", 0
    elif brick_free_slots == 0:
        reason, to_start = "brick_at_capacity", 0
    else:
        reason, to_start = "below_target_brick_refill", min(deficit, brick_free_slots)
    return BrickRefillPlan(
        host=BRICK_HOST,
        active=active,
        deficit=deficit,
        to_start=to_start,
        reason=reason,
        online=brick_online,
        free_slots=brick_free_slots,
    )


def lane_target_payload(active: int, *, brick_online: bool = False, brick_free_slots: int = 0) -> dict[str, object]:
    """JSON-ready inventory section combining target band, reviewer reservation, and Brick refill."""
    status = lane_target_status(active)
    refill = plan_brick_refill(active, brick_online=brick_online, brick_free_slots=brick_free_slots)
    return {
        "lane_target": {
            "min": status.minimum,
            "max": status.maximum,
            "active": status.active,
            "status": status.status,
            "deficit": status.deficit,
            "excess": status.excess,
            "headroom": status.headroom,
        },
        "reviewer_reservation": {
            "reserve": REVIEWER_RESERVE,
            "implementer_max": LANE_TARGET_MAX - REVIEWER_RESERVE,
            "reviewer_max": LANE_TARGET_MAX,
            "reviewer_first_threshold": LANE_TARGET_MAX - REVIEWER_RESERVE,
        },
        "brick_refill": {
            "host": refill.host,
            "online": refill.online,
            "free_slots": refill.free_slots,
            "deficit": refill.deficit,
            "to_start": refill.to_start,
            "reason": refill.reason,
        },
    }
