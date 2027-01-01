"""18-24 lane target, reviewer-first reservation, and refill-host auto-refill (#5102).

Pure policy for the fleet CLI inventory: keep active lanes inside an 18-24
band, reserve the top slots for reviewers so review capacity is never starved
by implementers, and refill from the refill host (see ``REFILL_HOST``) when below the floor.

Observed-state refill (#5302, panel th_05d640687afb change 2): ``plan_observed_refill``
derives the counters from the live lane inventory and the vacancy observations instead of
trusting caller-supplied numbers, and puts e2e vacancies first in the launch queue.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from coordination.default_host_aliases import DEFAULT_REFILL_HOST

LANE_TARGET_MIN = 18
LANE_TARGET_MAX = 24
REVIEWER_RESERVE = 4
REFILL_HOST = DEFAULT_REFILL_HOST
_REVIEWER_ROLES = frozenset({"reviewer", "review"})

#: Model tiers for refill lanes (#5678), mirroring ``staff.model_tiers.TIER_NAMES``:
#: ``routine`` is the cheap default; only ``complex`` is premium.
REFILL_TIERS: Final = ("routine", "standard", "complex")
REFILL_TIER_DEFAULT: Final = "routine"
PREMIUM_TIER: Final = "complex"

#: ``activity_sessions.SessionStatus`` values that no longer occupy a lane slot.
#: Anything else (``live``/``idle``/``blocked``/``uncaptured`` and unknown statuses)
#: counts as occupying — fail-closed, so vocabulary drift never over-refills.
FREEING_LANE_STATUSES: Final = frozenset({"stale", "ended"})

#: Normalized vacancy kinds whose free slots a refill must launch into first.
E2E_VACANCY_KINDS: Final = frozenset({"e2e", "end-to-end"})


def _require_non_negative(name: str, value: int) -> None:
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")


def _require_int_slot(name: str, value: object) -> int:
    """A slot count must be a real int: bool, float (incl. NaN/inf) and other types fail."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {value!r}")
    _require_non_negative(name, value)
    return value


def _require_observed_str(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip().lower()


def _require_row(name: str, row: object) -> Mapping[str, object]:
    if isinstance(row, bool) or not isinstance(row, Mapping):
        raise ValueError(f"{name} must be a mapping, got {type(row).__name__}")
    return row


def _require_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {value!r}")
    return value


def _require_tier(name: str, value: object) -> str:
    if not isinstance(value, str) or value.strip().lower() not in REFILL_TIERS:
        raise ValueError(f"{name} must be one of {', '.join(REFILL_TIERS)}, got {value!r}")
    return value.strip().lower()


def resolve_refill_model_tier(*, complex_work: object = False, model_tier: object = None) -> str:
    """Refill tier (#5678): cheap ``routine`` by default; premium only via explicit complex work.

    Pre: ``complex_work`` is a real bool; ``model_tier`` is None or a known tier string.
    Post: returns a known tier; ``complex`` (premium) is returned only when
    ``complex_work`` is True or an explicit complex tier was gated by it.
    Explicit non-premium tiers are preserved as given.
    """
    explicit = _require_bool("complex_work", complex_work)
    if model_tier is None:
        return PREMIUM_TIER if explicit else REFILL_TIER_DEFAULT
    tier = _require_tier("model_tier", model_tier)
    if tier == PREMIUM_TIER and not explicit:
        raise ValueError("model_tier 'complex' is premium and requires explicit complex_work=True")
    return tier


def is_premium_tier(tier: object) -> bool:
    """True only for the premium ``complex`` tier; unknown/wrong-type tiers raise."""
    return _require_tier("model_tier", tier) == PREMIUM_TIER


def annotate_premium_lanes(lanes: Iterable[Mapping[str, object]]) -> tuple[dict[str, object], ...]:
    """Copy lane rows with ``is_premium``/``premium_lane`` flags for the tile (#5678).

    Observational counterpart to :func:`resolve_refill_model_tier`: a lane already
    running a complex tier (or marked complex work) is flagged premium even without
    the planning gate. Rows are validated (mapping, known tier, real-bool flag) and
    never mutated. Post: each copy's flags equal ``tier == complex or complex_work``.
    """
    annotated: list[dict[str, object]] = []
    for row in lanes:
        record = _require_row("lane row", row)
        premium = False
        if "model_tier" in record:
            premium = _require_tier("model_tier", record.get("model_tier")) == PREMIUM_TIER
        if "complex_work" in record:
            premium = premium or _require_bool("complex_work", record.get("complex_work"))
        copied = dict(record)
        copied["is_premium"] = premium
        copied["premium_lane"] = premium
        annotated.append(copied)
    return tuple(annotated)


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
class RefillPlan:
    host: str
    active: int
    deficit: int
    to_start: int
    reason: str
    online: bool
    free_slots: int
    model_tier: str = REFILL_TIER_DEFAULT
    is_premium: bool = False
    complex_work: bool = False


def lane_target_status(active: int) -> LaneTargetStatus:
    """Band status for ``active`` lanes. Precondition: ``active`` is a real int ``>= 0``."""
    active = _require_int_slot("active", active)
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
    active = _require_int_slot("active", active)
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


def plan_refill(
    active: int,
    *,
    host: str = REFILL_HOST,
    refill_online: bool,
    refill_free_slots: int,
    complex_work: bool = False,
    model_tier: str | None = None,
) -> RefillPlan:
    """Refill-host auto-refill: start only enough lanes on the refill host to reach the 18 floor.

    Model routing (#5678): refilled lanes default to the cheap ``routine`` tier;
    the premium ``complex`` tier requires ``complex_work=True`` (see
    :func:`resolve_refill_model_tier`). ``refill_online`` must be a real bool and
    the counts real ints ``>= 0`` (bool/NaN/inf/wrong types raise).
    """
    active = _require_int_slot("active", active)
    refill_free_slots = _require_int_slot("refill_free_slots", refill_free_slots)
    refill_online = _require_bool("refill_online", refill_online)
    tier = resolve_refill_model_tier(complex_work=complex_work, model_tier=model_tier)
    complex_flag = _require_bool("complex_work", complex_work)
    if host.strip().lower() != REFILL_HOST:
        raise ValueError(f"host must be {REFILL_HOST!r} for refill, got {host!r}")
    deficit = max(0, LANE_TARGET_MIN - active)
    if deficit == 0:
        reason, to_start = "at_or_above_minimum", 0
    elif not refill_online:
        reason, to_start = "refill_offline", 0
    elif refill_free_slots == 0:
        reason, to_start = "refill_at_capacity", 0
    else:
        reason, to_start = "below_target_refill", min(deficit, refill_free_slots)
    return RefillPlan(
        host=REFILL_HOST,
        active=active,
        deficit=deficit,
        to_start=to_start,
        reason=reason,
        online=refill_online,
        free_slots=refill_free_slots,
        model_tier=tier,
        is_premium=tier == PREMIUM_TIER,
        complex_work=complex_flag,
    )


def _refill_section(refill: RefillPlan) -> dict[str, object]:
    return {
        "host": refill.host,
        "online": refill.online,
        "free_slots": refill.free_slots,
        "deficit": refill.deficit,
        "to_start": refill.to_start,
        "reason": refill.reason,
        "model_tier": refill.model_tier,
        "is_premium": refill.is_premium,
        "premium_lane": refill.is_premium,
        "complex_work": refill.complex_work,
    }


def lane_target_payload(
    active: int,
    *,
    refill_online: bool = False,
    refill_free_slots: int = 0,
    complex_work: bool = False,
    model_tier: str | None = None,
) -> dict[str, object]:
    """JSON-ready inventory section combining target band, reviewer reservation, and refill."""
    status = lane_target_status(active)
    refill = plan_refill(
        active,
        refill_online=refill_online,
        refill_free_slots=refill_free_slots,
        complex_work=complex_work,
        model_tier=model_tier,
    )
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
        "refill": _refill_section(refill),
    }


@dataclass(frozen=True)
class ObservedRefillPlan:
    """Refill verdict recomputed from observations, plus the e2e-prioritized launch queue."""

    refill: RefillPlan
    lanes_observed: int
    active_lanes: int
    vacancies_observed: int
    e2e_free_slots: int
    launch_kinds: tuple[str, ...]


def _observed_active_lanes(lanes: Iterable[Mapping[str, object]]) -> tuple[int, int]:
    """Count ``(rows_seen, occupying)`` from a live lane inventory. Post: ``occupying <= rows_seen``."""
    rows_seen = 0
    occupying = 0
    for row in lanes:
        record = _require_row("lane inventory row", row)
        rows_seen += 1
        status = _require_observed_str("lane status", record.get("status"))
        if status not in FREEING_LANE_STATUSES:
            occupying += 1
    return rows_seen, occupying


def _observed_refill_vacancies(
    vacancies: Iterable[Mapping[str, object]], host: str
) -> tuple[int, int, int, list[tuple[str, int]], list[tuple[str, int]]]:
    """Read the vacancy observations for ``host``.

    Post: ``(records_on_host, total_free_slots, e2e_free_slots, e2e_runs, other_runs)``
    with the run lists in observation order; total equals the sum of both run lists.
    """
    records = 0
    total = 0
    e2e_total = 0
    e2e_runs: list[tuple[str, int]] = []
    other_runs: list[tuple[str, int]] = []
    for row in vacancies:
        record = _require_row("vacancy row", row)
        record_host = _require_observed_str("vacancy host", record.get("host"))
        kind = _require_observed_str("vacancy kind", record.get("kind"))
        free_slots = _require_int_slot("free_slots", record.get("free_slots"))
        if record_host != host.strip().lower():
            continue
        records += 1
        total += free_slots
        if kind in E2E_VACANCY_KINDS:
            e2e_total += free_slots
            e2e_runs.append((kind, free_slots))
        else:
            other_runs.append((kind, free_slots))
    return records, total, e2e_total, e2e_runs, other_runs


def _launch_queue(runs: list[tuple[str, int]], limit: int) -> tuple[str, ...]:
    """Expand vacancy runs into one entry per lane to launch, capped at ``limit``."""
    queue: list[str] = []
    for kind, free_slots in runs:
        for _ in range(free_slots):
            if len(queue) >= limit:
                return tuple(queue)
            queue.append(kind)
    return tuple(queue)


def plan_observed_refill(
    lanes: Iterable[Mapping[str, object]],
    vacancies: Iterable[Mapping[str, object]],
    *,
    host: str = REFILL_HOST,
    complex_work: bool = False,
    model_tier: str | None = None,
) -> ObservedRefillPlan:
    """Observed-state refill (#5302): derive every counter from what the fleet reports.

    Pre: ``lanes`` are live-inventory rows (each mapping with a non-empty ``status``
    string), ``vacancies`` are observation records (``host``, ``kind``, integer
    ``free_slots >= 0``); malformed rows raise :class:`ValueError`. ``host`` must be the
    refill host, matching :func:`plan_refill`.
    Post: the refill host counts as online only when it produced at least one vacancy
    record; ``refill`` is the delegated counter-level plan; ``launch_kinds`` has exactly
    ``refill.to_start`` entries with every e2e vacancy scheduled before any other kind.
    """
    if host.strip().lower() != REFILL_HOST:
        raise ValueError(f"host must be {REFILL_HOST!r} for refill, got {host!r}")
    lanes_observed, active = _observed_active_lanes(lanes)
    records, free_slots, e2e_free_slots, e2e_runs, other_runs = _observed_refill_vacancies(vacancies, host)
    refill = plan_refill(
        active,
        refill_online=records > 0,
        refill_free_slots=free_slots,
        complex_work=complex_work,
        model_tier=model_tier,
    )
    return ObservedRefillPlan(
        refill=refill,
        lanes_observed=lanes_observed,
        active_lanes=active,
        vacancies_observed=records,
        e2e_free_slots=e2e_free_slots,
        launch_kinds=_launch_queue([*e2e_runs, *other_runs], refill.to_start),
    )


def observed_refill_payload(
    lanes: Iterable[Mapping[str, object]],
    vacancies: Iterable[Mapping[str, object]],
    *,
    host: str = REFILL_HOST,
    complex_work: bool = False,
    model_tier: str | None = None,
) -> dict[str, object]:
    """JSON-ready inventory section from observations; same shape as ``lane_target_payload``."""
    plan = plan_observed_refill(lanes, vacancies, host=host, complex_work=complex_work, model_tier=model_tier)
    base = lane_target_payload(
        plan.refill.active,
        refill_online=plan.refill.online,
        refill_free_slots=plan.refill.free_slots,
        complex_work=plan.refill.complex_work,
        model_tier=plan.refill.model_tier if plan.refill.model_tier != PREMIUM_TIER else PREMIUM_TIER,
    )
    refill_section = _refill_section(plan.refill)
    refill_section.update(
        {
            "e2e_free_slots": plan.e2e_free_slots,
            "launch_kinds": list(plan.launch_kinds),
        }
    )
    return {
        **base,
        "refill": refill_section,
        "observed": {
            "lanes": plan.lanes_observed,
            "active_lanes": plan.active_lanes,
            "vacancies": plan.vacancies_observed,
        },
    }


@dataclass(frozen=True)
class ObservedState:
    """Lane/vacancy rows derived from authoritative session and capacity rows (#5302)."""

    lanes: tuple[dict[str, object], ...]
    vacancies: tuple[dict[str, object], ...]


def derive_observed_state(
    sessions: Iterable[Mapping[str, object]],
    capacities: Iterable[Mapping[str, object]],
) -> ObservedState:
    """Produce observed lanes/vacancies from session rows and capacity rows.

    Pre: ``sessions`` carry ``node``/``status`` non-empty strings (the
    ``activity_sessions.SessionSummary`` vocabulary); ``capacities`` carry
    ``host``/``kind`` non-empty strings and real-int ``total_slots`` /
    ``occupied_slots >= 0``. Malformed, bool/NaN/inf and out-of-range values
    raise :class:`ValueError`, per ``_require_int_slot``. Post: lane rows are
    ``{"status", "host"}`` copies; vacancy ``free_slots`` is recomputed as
    ``total_slots - occupied_slots`` (any caller-supplied ``free_slots`` is
    ignored), ``occupied > total`` and duplicate normalized ``(host, kind)``
    capacity rows raise, so a forged record cannot inflate the launch queue.
    """
    lanes: list[dict[str, object]] = []
    for row in sessions:
        record = _require_row("session row", row)
        node = _require_observed_str("session node", record.get("node"))
        status = _require_observed_str("session status", record.get("status"))
        lanes.append({"status": status, "host": node})
    vacancies: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for row in capacities:
        record = _require_row("capacity row", row)
        host = _require_observed_str("capacity host", record.get("host"))
        kind = _require_observed_str("capacity kind", record.get("kind"))
        total = _require_int_slot("total_slots", record.get("total_slots"))
        occupied = _require_int_slot("occupied_slots", record.get("occupied_slots"))
        if occupied > total:
            raise ValueError(f"occupied_slots exceeds total_slots: {occupied} > {total}")
        key = (host, kind)
        if key in seen:
            raise ValueError(f"duplicate capacity row for host={host!r} kind={kind!r}")
        seen.add(key)
        vacancies.append({"host": host, "kind": kind, "free_slots": total - occupied})
    return ObservedState(lanes=tuple(lanes), vacancies=tuple(vacancies))


def planned_observed_state_payload(
    state: ObservedState, *, host: str = REFILL_HOST, complex_work: bool = False, model_tier: str | None = None
) -> dict[str, object]:
    """JSON-ready refill payload recomputed from a derived :class:`ObservedState`."""
    return observed_refill_payload(
        state.lanes, state.vacancies, host=host, complex_work=complex_work, model_tier=model_tier
    )
