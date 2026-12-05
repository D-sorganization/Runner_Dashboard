"""Hub ingest for shepherd ISA-18.2 sweeps (#4857 exact-head review).

The merge shepherd runs as an Actions job on the bulk pool. Its sqlite, push
transport and budget state are host-local, so evaluating alarms there made every
delivery path a no-op. The job classifies PR nodes into compact ``PullFacts`` and
POSTs them here; the controller then runs in the hub process against the live
agent-bus store, the initialized push transport, the ``BudgetGuard`` and one
state directory.

``staff.relay.write`` is the fleet bearer's machine-write scope (same contract as
the thread relay, #1488); the shared ``HUB_FLEET_TOKEN`` authenticates the job.
No ``Idempotency-Key`` is required: a replayed sweep is made idempotent by the
durable incident latch plus the bus ``idempotency_key`` (a replay does not post
again), and a replayed heartbeat only shortens a future gap measurement.

Machine-only route: it is deliberately absent from the browser path allow-list
(``browser_route_policy``) and from the published OpenAPI surface, exactly like
``routers/staff_rd_barb.py``.
"""

# ruff: noqa: B008
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends
from identity import Principal, require_scope
from pydantic import BaseModel, ConfigDict, Field, model_validator
from staff.isa18_abnormal_alarms import PullFacts, default_controller

log = logging.getLogger("dashboard.staff.isa18_ingest")

router = APIRouter(tags=["staff-isa18"], include_in_schema=False)


class SweepPull(BaseModel):
    """One shepherd-classified pull (mirror of ``PullFacts``, #4857)."""

    model_config = ConfigDict(extra="forbid")

    number: int = Field(gt=0)
    eligible_unheld: bool = False
    stale_changes_requested_sole: bool = False
    manual_hold: bool = False
    manual_dequeue: bool = False
    bounce_limit: bool = False


class SweepIn(BaseModel):
    """A shepherd pass event. Pre: ``observed_at`` is timezone-aware."""

    model_config = ConfigDict(extra="forbid")

    event: Literal["heartbeat", "repo_sweep"]
    observed_at: datetime
    repo: str = ""
    queue_depth: int = Field(default=0, ge=0)
    pulls: list[SweepPull] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def _check(self) -> SweepIn:
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        if self.event == "repo_sweep" and not self.repo:
            raise ValueError("repo is required for a repo_sweep event")
        return self


def _result_payload(result: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "wakes": [wake.incident_id for wake in result.wakes],
        "operator": [alarm.kind for alarm in result.operator],
        "skips": [[kind, reason] for kind, reason in result.skips],
    }


@router.post("/isa18/sweep")
async def ingest_sweep(
    body: SweepIn,
    caller: Principal = Depends(require_scope("staff.relay.write")),
) -> dict[str, Any]:
    """Evaluate one shepherd sweep inside the hub process."""
    controller = default_controller()
    if body.event == "heartbeat":
        controller.observe_heartbeat(now=body.observed_at)
        log.info("isa18 heartbeat recorded by %s", caller.id)
        return {"ok": True, "event": "heartbeat"}
    result = controller.observe_facts(
        body.repo,
        body.queue_depth,
        tuple(PullFacts(**pull.model_dump()) for pull in body.pulls),
        now=body.observed_at,
    )
    log.info("isa18 sweep for %s by %s: %s", body.repo, caller.id, result.skips)
    return _result_payload(result)
