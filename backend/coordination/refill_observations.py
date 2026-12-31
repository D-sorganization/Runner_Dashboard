"""Reconcile a complete driver census with durable lane exits (#5302)."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict, deque
from typing import Self, cast

from activity_sessions import LIVE_WINDOW_SECONDS
from coordination.lane_target import (
    E2E_VACANCY_KINDS,
    REFILL_HOST,
    derive_observed_state,
    planned_observed_state_payload,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

START_GRACE_S = 300  # Same unconfirmed-start window as the refill driver.


class RefillSlot(BaseModel):
    """One physical slot. Omit run_id for a vacancy and starting_at once running."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, allow_inf_nan=False)
    host: str = Field(min_length=1, max_length=128)
    lane_id: str = Field(min_length=1, max_length=128)
    kind: str = Field(min_length=1, max_length=64)
    accepts_e2e: bool = False
    run_id: str | None = Field(None, min_length=1, max_length=128)
    starting_at: float | None = Field(None, ge=0)


class RefillCensus(BaseModel):
    """One fleet-wide observation with Unix seconds and driver-confirmed eligibility."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    observed_at: float = Field(ge=0)
    complete: bool
    e2e_eligible: bool
    slots: list[RefillSlot] = Field(max_length=512)

    @model_validator(mode="after")
    def check_slots(self) -> Self:
        keys = {(s.host.lower(), s.lane_id) for s in self.slots}
        runs = [s.run_id for s in self.slots if s.run_id]
        if not self.complete or len(keys) != len(self.slots) or len(set(runs)) != len(runs):
            raise ValueError("require complete inventory with distinct slots and run IDs")
        for slot in self.slots:
            if slot.starting_at is not None and (not slot.run_id or slot.starting_at > self.observed_at):
                raise ValueError("pending starts require a run ID and a start no later than the observation")
        return self

    def plan(self, exited: set[tuple[str, str, str]], now: float) -> dict[str, object]:
        """A late exit must match all three identifiers to free the current occupant."""
        sessions = []
        free = []
        occupied: Counter[str] = Counter()
        served = False
        for slot in self.slots:
            host, kind = slot.host.lower(), slot.kind.lower()
            running = slot.starting_at is None
            current = slot.run_id and (host, slot.lane_id, slot.run_id) not in exited
            if current and (slot.starting_at is None or now - slot.starting_at < START_GRACE_S):
                sessions.append({"node": host, "status": "live" if running else "starting"})
                served |= kind in E2E_VACANCY_KINDS
                if host == REFILL_HOST:
                    occupied[kind] += 1
            elif host == REFILL_HOST:
                free.append(slot)
        demand = self.e2e_eligible and not served
        openings: defaultdict[str, deque[str]] = defaultdict(deque)
        for slot in free:
            kind = slot.kind.lower()
            if demand and slot.accepts_e2e:
                kind, demand = "e2e", False
            elif kind in E2E_VACANCY_KINDS:
                kind = "implementer"
            openings[kind].append(slot.lane_id)
        capacities = [
            {
                "host": REFILL_HOST,
                "kind": kind,
                "total_slots": occupied[kind] + len(openings[kind]),
                "occupied_slots": occupied[kind],
            }
            for kind in dict.fromkeys([*openings, *occupied])
        ]
        payload = planned_observed_state_payload(derive_observed_state(sessions, capacities))
        refill = cast(dict[str, list[str]], payload["refill"])
        payload["launch_slots"] = [openings[kind].popleft() for kind in refill["launch_kinds"]]
        payload["observed_at"] = self.observed_at
        return payload


def current_inventory(db: sqlite3.Connection, now: float) -> dict[str, object]:
    """Read the census and exits from one snapshot under the service lock."""
    if db.in_transaction:
        return _inventory_from_snapshot(db, now)
    # Autocommit SELECTs can otherwise combine an old census with a late exit
    # recorded after a different hub has already replaced the occupant.
    with db:
        db.execute("BEGIN")
        return _inventory_from_snapshot(db, now)


def _inventory_from_snapshot(db: sqlite3.Connection, now: float) -> dict[str, object]:
    """Never send an old or future observation to the launcher."""
    row = db.execute("SELECT observed_at, payload FROM refill_census WHERE id=1").fetchone()
    if not row or not 0 <= now - row[0] <= LIVE_WINDOW_SECONDS:
        return {}
    census = RefillCensus.model_validate_json(row[1])
    runs = [s.run_id for s in census.slots if s.run_id]
    exited: set[tuple[str, str, str]] = set()
    if runs:
        params = ",".join("?" for _ in runs)
        rows = db.execute(f"SELECT host, lane_id, run_id FROM lane_exits WHERE run_id IN ({params})", runs)
        exited = {(host.lower(), lane, run) for host, lane, run in rows}
    return {"inventory": census.plan(exited, now)}
