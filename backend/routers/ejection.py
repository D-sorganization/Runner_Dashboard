"""HTTP entry for the ejection responder (#4920).

Writes need ``coordination.write``. Reads need a fleet peer. The raw GitHub
webhook authenticates by ``X-Hub-Signature-256`` against
``GITHUB_WEBHOOK_SECRET`` (fail closed when unset) and is exempt from the
operator CSRF check for that reason. Every handler builds one responder from
the environment and does not touch hold labels.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from typing import Annotated, Any

from ci_fix_events import GITHUB_WEBHOOK_SECRET_ENV, verify_github_signature
from coordination.ejection_events import parse_failure_delivery
from coordination.ejection_ports import build_responder
from coordination.ejection_responder import ContractError, FailureEvent, FailureEvidence
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from identity import require_fleet_peer, require_scope
from pydantic import BaseModel, Field

log = logging.getLogger("dashboard.ejection.router")

router = APIRouter(prefix="/api/coordination/ejection", tags=["ejection-responder"])
WEBHOOK_PATH = "/api/coordination/ejection/webhook"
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


@router.post("/webhook", status_code=202)
async def ejection_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: str = Header("", alias="X-GitHub-Event"),
) -> dict[str, Any]:
    """Accept one signed raw GitHub delivery.

    Pre: ``request`` carries the exact bytes GitHub signed.
    Post: 503 without ``GITHUB_WEBHOOK_SECRET``, 401 on a bad signature, 400 on
    invalid JSON and 422 on a non-object body or a malformed delivery identity.
    A delivery that is not an ejection trigger is 202 ``accepted=False``; an
    accepted one is ingested idempotently by the responder.
    """
    body = await request.body()
    secret = os.environ.get(GITHUB_WEBHOOK_SECRET_ENV, "").strip()
    if not secret:
        log.error("ejection webhook: %s is not set; rejecting delivery", GITHUB_WEBHOOK_SECRET_ENV)
        raise HTTPException(status_code=503, detail="GitHub webhook secret not configured")
    if not verify_github_signature(body, x_hub_signature_256, secret):
        raise HTTPException(status_code=401, detail="Signature verification failed")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Expected JSON object body")
    try:
        ingested = parse_failure_delivery(x_github_event, payload)
    except ContractError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if ingested is None:
        return {"accepted": False, "reason": "event is not an ejection trigger"}
    return {"accepted": True, "decision": _public(build_responder().ingest(ingested.event))}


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
