"""HTTP entry for the ejection responder (#4920).

Writes need ``coordination.write``. Reads need a fleet peer. The handler
builds one responder from the environment and does not touch hold labels.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from coordination.ejection_ports import build_responder
from coordination.ejection_responder import FailureEvent, FailureEvidence
from fastapi import APIRouter, Depends
from identity import require_fleet_peer, require_scope
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/coordination/ejection", tags=["ejection-responder"])
require_ejection_writer = require_scope("coordination.write")
require_ejection_reader = require_fleet_peer
_Writer = Annotated[Any, Depends(require_ejection_writer)]
_Reader = Annotated[Any, Depends(require_ejection_reader)]


class EvidenceIn(BaseModel):
    job_name: str = Field(min_length=1, max_length=200)
    conclusion: str = Field(max_length=40)
    log_excerpt: str = Field(max_length=4000)


class EventIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    repo: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=40)
    action: str = Field(min_length=1, max_length=40)
    head_oid: str = Field(min_length=7, max_length=64)
    branch: str = Field(min_length=1, max_length=300)
    conclusion: str = Field(max_length=40)
    occurred_at: str = Field(min_length=1, max_length=40)
    evidence: list[EvidenceIn] = Field(max_length=20)


class ReconcileIn(BaseModel):
    events: list[EventIn] = Field(max_length=50)


class GreenHeadIn(BaseModel):
    repo: str = Field(min_length=1, max_length=200)
    pr: int = Field(ge=1)
    head_oid: str = Field(min_length=7, max_length=64)
    checks_green: bool
    author: str = Field(max_length=200)


def _to_event(body: EventIn) -> FailureEvent:
    return FailureEvent(
        event_id=body.event_id,
        repo=body.repo,
        source=body.source,
        action=body.action,
        head_oid=body.head_oid,
        branch=body.branch,
        conclusion=body.conclusion,
        occurred_at=body.occurred_at,
        evidence=tuple(FailureEvidence(item.job_name, item.conclusion, item.log_excerpt) for item in body.evidence),
    )


def _public(decision: Any) -> dict[str, Any]:
    audit = decision.audit
    return {
        "decision": decision.decision,
        "issue_number": decision.issue_number,
        "lane_id": decision.lane_id,
        "audit": None
        if audit is None
        else {
            "action": audit.action,
            "repo": audit.repo,
            "event_id": audit.event_id,
            "head_oid": audit.head_oid,
            "category": audit.category,
            "signature": audit.signature,
            "decision": audit.decision,
            "detail": audit.detail,
            "at": audit.at,
        },
    }


@router.post("/events")
def post_ejection_event(body: EventIn, _: _Writer) -> dict[str, Any]:
    """Ingest one merge_group or red-main failure."""
    return _public(build_responder().ingest(_to_event(body)))


@router.post("/reconcile")
def post_ejection_reconcile(body: ReconcileIn, _: _Writer) -> dict[str, Any]:
    """Run the deterministic reconcile sweep when its window has elapsed."""
    decided = build_responder().reconcile([_to_event(item) for item in body.events], datetime.now(UTC))
    return {"decisions": [_public(item) for item in decided]}


@router.post("/green-head")
def post_green_head(body: GreenHeadIn, _: _Writer) -> dict[str, Any]:
    """Route one new green head to independent review."""
    decided = build_responder().route_green_head(
        repo=body.repo,
        pr=body.pr,
        head_oid=body.head_oid,
        checks_green=body.checks_green,
        author=body.author,
    )
    return _public(decided)


@router.get("/dispatches")
def get_dispatches(_: _Reader) -> dict[str, Any]:
    """List durable fix-lane orders. This does not start a process."""
    return {"dispatches": build_responder().dispatches()}
