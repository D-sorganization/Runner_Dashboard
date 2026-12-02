"""Scheduled-role liveness: "when did this role last succeed?" (issue #1209).

The previous sweep mechanism stopped on 2026-05-27 and nobody noticed for four
months because nothing watched last-success. For every dispatchable role with a
``schedule`` this module derives, from the node-local run store and the
scheduler state file, a status:

  ``ok``      the latest successful run is younger than 1.5 schedule intervals;
  ``late``    older than 1.5 intervals but younger than 3;
  ``dead``    older than 3 intervals but younger than 10 — or the role has
              fired at least once and never succeeded (a still-active first
              attempt is ``late``);
  ``retired`` older than 10 intervals: scheduling almost certainly moved to
              another node (leader election; #3315) rather than this role
              being actually broken — excluded from ``ALERT_STATUSES`` so it
              stops paging once it has aged out;
  ``never``   no run exists and the scheduler has not fired the role.

``compute_liveness`` is pure (roles, store, scheduler state, now). A role
turning ``dead`` is recorded once per role per six hours as a ``staff_role_dead``
fleet event (``notify_dead``); the debounce lives in memory.

Ageing runs on the role's clock, not wall clock: ``age_seconds`` counts only the time
its ``window`` was open, since :mod:`staff.scheduler` deliberately skips slots outside it
(#4760). A role that finished its last in-window slot on time stays ``ok`` while paused
and still turns ``late``/``dead`` once it misses slots it was actually allowed to run.

A node that does not own a role's schedule must not page from its history: with
``STAFF_SCHEDULER_ENABLED=0`` the whole node, or with a placement pinning the role's
schedule home to a peer just that role, is excluded via ``alert_suppressed_roles``
passed to ``compute_liveness(alert_suppressed=...)`` (#4808).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from fleet_events import FleetEvent, get_event_store
from staff.schedule import DEFAULT_TZ, next_fire, open_seconds, parse_cron
from staff.schedule_placement import schedule_host_for_role
from staff.scheduler import state_path
from staff.store import ACTIVE_STATUSES, RunRecord

from staff.roles import RoleSpec

log = logging.getLogger("dashboard.staff.liveness")

LIVENESS_STATUSES = ("ok", "late", "dead", "retired", "never")
ALERT_STATUSES = ("late", "dead")
LATE_FACTOR = 1.5
DEAD_FACTOR = 3.0
RETIRED_FACTOR = 10.0
DEAD_EVENT_DEBOUNCE_SECONDS = 6 * 3600
DEAD_EVENT_KIND: Final = "staff_role_dead"


class RunLookup(Protocol):
    """The slice of ``RunStore`` liveness needs (LoD: nothing else is reached)."""

    def list_runs(
        self, limit: int = ..., role: str | None = ..., status: str | None = ..., since: str | None = ...
    ) -> list[RunRecord]: ...


@dataclass(frozen=True)
class RoleLiveness:
    """Flat liveness row for one scheduled role (one entry in ``board.liveness``)."""

    role: str
    schedule: str
    status: str
    last_success: str | None
    last_attempt: str | None
    last_fired: str | None
    next_fire: str | None
    expected_interval_seconds: int | None
    age_seconds: int | None

    def to_dict(self) -> dict[str, Any]:
        assert self.status in LIVENESS_STATUSES, self.status  # noqa: S101
        return asdict(self)


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def expected_interval_seconds(schedule: str, now: datetime, tz: str = DEFAULT_TZ) -> int | None:
    """Largest gap between consecutive fires after ``now`` (worst-case schedule spacing).

    Using only the next two fires understates multi-fire crons (for example ``0 6,23 * * *``
    would look like 7h between 11 PM and 6 AM and falsely mark an on-time 6 AM success as
    ``late`` by evening). ``None`` for a bad cron.
    """
    try:
        spec = parse_cron(schedule)
        fires: list[datetime] = []
        cursor = now
        for _ in range(8):
            nxt = next_fire(spec, cursor, tz)
            fires.append(nxt)
            cursor = nxt
    except ValueError:
        return None
    if len(fires) < 2:
        return None
    gaps = [int((fires[i + 1] - fires[i]).total_seconds()) for i in range(len(fires) - 1)]
    return max(gaps)


def _latest(store: RunLookup, role: str, status: str | None = None) -> RunRecord | None:
    runs = store.list_runs(limit=1, role=role, status=status)
    return runs[0] if runs else None


def _classify(age: float, interval: int | None) -> str:
    if interval is None or interval <= 0:
        return "ok"
    if age > RETIRED_FACTOR * interval:
        return "retired"
    if age > DEAD_FACTOR * interval:
        return "dead"
    if age > LATE_FACTOR * interval:
        return "late"
    return "ok"


def role_liveness(
    role: RoleSpec, store: RunLookup, state: dict[str, Any], now: datetime, tz: str = DEFAULT_TZ
) -> RoleLiveness:
    """Liveness of one scheduled role at ``now``. Pre: ``role.schedule`` is set, ``now`` is aware."""
    assert role.schedule, f"{role.name} has no schedule"  # noqa: S101
    assert now.tzinfo is not None, "now must be timezone-aware"  # noqa: S101
    interval = expected_interval_seconds(role.schedule, now, tz)
    success = _latest(store, role.name, "succeeded")
    attempt = _latest(store, role.name)
    success_at = _parse_iso((success.ended_at or success.created_at) if success else None)
    attempt_at = _parse_iso(attempt.created_at if attempt else None)
    fired_at = _parse_iso(str(state.get("last_fired") or "") or None)
    age: int | None = None
    if success_at is not None:
        age = open_seconds(success_at, now, role.window, tz)
        status = _classify(age, interval)
    elif fired_at is not None or attempt_at is not None:
        anchor = max(t for t in (fired_at, attempt_at) if t is not None)
        age = open_seconds(anchor, now, role.window, tz)
        if attempt is not None and attempt.status in ACTIVE_STATUSES:
            status = "late"
        elif interval is not None and interval > 0 and age > RETIRED_FACTOR * interval:
            status = "retired"
        else:
            status = "dead"
    else:
        status = "never"
    upcoming: str | None = None
    if interval is not None:
        upcoming = next_fire(role.schedule, now, tz).isoformat()
    return RoleLiveness(
        role=role.name,
        schedule=role.schedule,
        status=status,
        last_success=success_at.isoformat() if success_at else None,
        last_attempt=attempt_at.isoformat() if attempt_at else None,
        last_fired=fired_at.isoformat() if fired_at else None,
        next_fire=upcoming,
        expected_interval_seconds=interval,
        age_seconds=age,
    )


def alert_suppressed_roles(
    roles: Mapping[str, RoleSpec],
    machine: str,
    scheduler_enabled: bool,
    placements: Mapping[str, str],
) -> frozenset[str]:
    """Roles whose late/dead alerts ``machine`` must not emit (#4808).

    A worker runs with ``STAFF_SCHEDULER_ENABLED=0`` because another host owns its
    schedules; a placement can also pin a single role's schedule home to a peer on an
    otherwise enabled node. This node's run store then holds only history for those
    roles, so their ageing rows are phantom alerts. Pre: ``placements`` maps role name
    to schedule-home host (``staff.schedule_placement.load_placements`` shape).
    Post: subset of the dispatchable scheduled roles — the whole set when the node's
    scheduler is off, else exactly the roles whose placement home is another machine.
    """
    scheduled = {name for name, role in roles.items() if role.schedule and role.dispatchable}
    if not scheduler_enabled:
        return frozenset(scheduled)
    return frozenset(name for name in scheduled if schedule_host_for_role(name, placements, machine) != machine)


def compute_liveness(
    roles: dict[str, RoleSpec],
    store: RunLookup,
    scheduler_state: dict[str, dict[str, Any]],
    now: datetime,
    tz: str = DEFAULT_TZ,
    *,
    alert_suppressed: Collection[str] = frozenset(),
) -> list[dict[str, Any]]:
    """One row per dispatchable scheduled role, sorted by name. Pure: no I/O beyond ``store``.

    Roles in ``alert_suppressed`` (from :func:`alert_suppressed_roles`) get no row at all:
    this node neither fires their schedule nor owns their schedule home, so reporting its
    stale history would only manufacture ``late``/``dead`` alerts (#4808).
    """
    rows = [
        role_liveness(role, store, scheduler_state.get(name, {}), now, tz).to_dict()
        for name, role in sorted(roles.items())
        if role.schedule and role.dispatchable and name not in alert_suppressed
    ]
    assert all(r["status"] in LIVENESS_STATUSES for r in rows)  # noqa: S101
    assert not any(r["role"] in alert_suppressed for r in rows)  # noqa: S101
    return rows


def load_scheduler_state(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """The scheduler's per-role ``{cursor, last_fired, last_reason}`` file; ``{}`` when absent or bad."""
    target = path or state_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    except (OSError, ValueError) as exc:
        log.warning("staff liveness: state file %s unreadable (%s)", target, exc)
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}


def alerts(rows: list[dict[str, Any]], machine: str | None = None) -> list[dict[str, Any]]:
    """The late/dead rows, optionally tagged with the machine they came from."""
    return [{**r, "machine": machine} if machine else dict(r) for r in rows if r.get("status") in ALERT_STATUSES]


_dead_notified: dict[str, float] = {}
_dead_lock = threading.Lock()


def notify_dead(rows: list[dict[str, Any]], machine: str, clock: float | None = None) -> list[str]:
    """Record one ``staff_role_dead`` fleet event per dead role per six hours. Returns the roles notified."""
    now = time.time() if clock is None else clock
    fired: list[str] = []
    with _dead_lock:
        for row in rows:
            if row.get("status") != "dead":
                continue
            role = str(row["role"])
            if now - _dead_notified.get(role, float("-inf")) < DEAD_EVENT_DEBOUNCE_SECONDS:
                continue
            _dead_notified[role] = now
            fired.append(role)
    for role in fired:
        row = next(r for r in rows if r["role"] == role)
        detail = f"last success {row.get('last_success') or 'never'}; schedule {row.get('schedule')}"
        log.warning("staff liveness: role %s is dead on %s (%s)", role, machine, detail)
        get_event_store().record(
            FleetEvent(
                ts=int(now * 1000),
                severity="warning",
                kind=DEAD_EVENT_KIND,
                title=f"Staff role {role} dead",
                detail=detail,
                node=machine,
            )  # fmt: skip
        )
    return fired


def reset_dead_notifications() -> None:
    with _dead_lock:
        _dead_notified.clear()
