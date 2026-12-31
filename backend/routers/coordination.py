"""Fleet Coordination API (epic #1192, issue #1229). Contract: ``docs/coordination-api.md``.

Routes (all under ``/api/coordination``):
  GET  /sessions            Board + staff runs + hub-registered lanes (``?repo=`` filter); staff_runs also listed.
  POST /sessions/register   Register/heartbeat a hub-local lane session (Cursor cloud, Barb).
  GET  /inbox               Messages and conflicts for ``?session=``.
  POST /presence            Register or renew presence (RM ``agent_communicate register``).
  POST /presence/release    Drop presence (RM ``release``).
  POST /messages            Send to a session or ``*`` (RM ``send``).
  POST /messages/ack        Acknowledge receipt (RM ``ack``).
  GET  /claims              Local claims read model for ``?repo=&issue=`` (#4597).
                           Freshness contract: ``source``, ``as_of``, ``stale``, ``age_sec``.
                           Live GitHub refresh stays on GET /claims/live.
  POST /claims              Check then lease; 409 when another agent holds it.
  POST /claims/release      Release the lease (RM ``release_agent_lease``).
  GET  /pr-duplicates       Pre-open duplicate PR check for ``?repo=&issue=&branch=`` (#4966).
  POST /pr-duplicates/supersede  Close the open PRs a merged PR superseded (#4966; dry run unless told).
  GET  /jobs                Claimable work (``?repo=&limit=&include_excluded=``); read-only (epic #2781 S1).
  POST /jobs/claim          Atomically claim a listed job with fencing (#2784).
  POST /jobs/release        Release a job-board claim (current fence required, #2784).
  POST /jobs/heartbeat      Renew a job-board claim TTL (#2785).
  GET  /jobs/releases       Recent job-board claim releases (activity projection; slice toward #2785).
  GET  /host-lanes          Fleet Home rows: host > repo > lane > PR, plus Unattributed work (#5217).
  GET  /briefing            Priorities, holds, sessions, staff runs, claim protocol and fleet rules.
  GET  /related             Open PR/issue overlap for one assigned issue; header-only on a repeat (#4947).
  GET  /postman/reports     Newest postman dry-run reports (what it would deliver; nothing is sent).
  POST /lane-prompts/force-release  Operator/admin release of a live checkout without its fence (#4677).

Auth: reads ``require_coordination_reader``; writes ``require_coordination_writer``
(scope ``coordination.write`` or the loopback orchestrator peer) plus the
CSRF header. Force-release uses ``require_priorities_writer`` (operator/admin).
A bot principal ``agent-<name>`` may only act as ``<name>`` on
sessions ``<name>-*`` (403 otherwise). Reads degrade to ``available: false``
with HTTP 200; failed RM writes return 502 with the script's ``error`` and
``guidance``; 409 when the issue is held or the sender has no live presence.
``/jobs``, ``/briefing``, ``/inbox``, ``/presence`` and ``/messages`` answer 503
``{error, retryable}`` (writes add ``outcome: unknown``) once the upstream misses
``COORDINATION_TIMEOUT``, so a lane is never left waiting on a stalled board (#4702).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from coordination import claim_telemetry, claims_shadow, postman_runner, pr_duplicates, related_issues, service
from coordination import host_lanes as host_lanes_mod
from coordination import job_releases as job_releases_mod
from coordination import jobs as jobs_mod
from coordination import lane_prompts as lane_prompts_mod
from coordination import provider_down_markers as provider_markers_mod
from coordination import provider_marker_restore as provider_marker_restore_mod
from coordination.auth import Caller, require_coordination_writer, require_priorities_writer
from coordination.board import BOARD_REPO, RMScriptError
from coordination.briefing import build_briefing
from coordination.claim_state import ClaimHistoryConflictError
from coordination.claims import (
    AgingPrBlockedError,
    ClaimHeldError,
    MissingLeaseTokenError,
    StaleLeaseTokenError,
    read_local,
)
from coordination.fleet_efficiency import BriefValidationError, fleet_efficiency_metadata
from coordination.issue_bounds import MAX_SQLITE_INTEGER
from coordination.jobs import JobIneligibleError, StaleFenceError
from coordination.lease_expiry import LeaseExpiredError
from coordination.models import (
    AGENT_PATTERN,
    BRANCH_PATTERN,
    REPO_PATTERN,
    SESSION_PATTERN,
    AckBody,
    ClaimBody,
    ClaimReleaseBody,
    HubSessionRegisterBody,
    JobClaimBody,
    JobHeartbeatBody,
    JobReleaseBody,
    MessageBody,
    PresenceBody,
    ReleaseBody,
    TwinSupersedeBody,
)
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from identity import Principal, require_coordination_reader, require_scope
from pydantic import BaseModel, Field
from routers.repo_query import bare_repo_query as _repo
from staff.barb_runtime import local_node_name
from staff.claim_guard import full_repo
from staff.store import get_run_store
from staff.tokens import active_run_id_for_principal

log = logging.getLogger("dashboard.coordination")
router = APIRouter(prefix="/api/coordination", tags=["coordination"])
WRITER = Depends(require_coordination_writer)  # one write-auth dependency for every POST
OPERATOR = Depends(require_priorities_writer)  # force-release: operator/admin only (#4677)
RELATED_READER = Depends(require_scope("coordination.related.read"))  # #4947 related-issue context
COORDINATION_TIMEOUT = 4.0


async def _bounded(operation: Awaitable[dict[str, Any]], *, write: bool = False) -> dict[str, Any]:
    """Bound response latency; a timed-out write may still complete in its worker."""
    try:
        return await asyncio.wait_for(operation, timeout=COORDINATION_TIMEOUT)
    except TimeoutError as exc:
        detail: dict[str, Any] = {"error": "coordination upstream timed out", "retryable": True}
        if write:
            detail.update(
                outcome="unknown", guidance="Check the board for delivery before retrying to avoid duplicates."
            )
        raise HTTPException(status_code=503, detail=detail, headers={"Retry-After": "5"}) from exc


async def _write(action: Callable[[], dict[str, Any]], caller: Caller, what: str) -> dict[str, Any]:
    """Run one RM write off the event loop and map its failures to HTTP (DRY for every POST)."""
    try:
        result = await run_in_threadpool(action)
    except ClaimHeldError as exc:
        claim_telemetry.record_blocked_exit("held")
        raise HTTPException(status_code=409, detail=exc.to_detail()) from exc
    except (AgingPrBlockedError, service.NotRegisteredError) as exc:
        raise HTTPException(status_code=409, detail=exc.to_detail()) from exc
    except (JobIneligibleError, StaleFenceError, StaleLeaseTokenError) as exc:
        raise HTTPException(status_code=409, detail=exc.to_detail()) from exc
    except ClaimHistoryConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "claim history conflict",
                "reason": str(exc),
                "guidance": "Reconcile the durable claim row with its decision history before retrying.",
            },
        ) from exc
    except MissingLeaseTokenError as exc:
        # A lane release that names no epoch is a contract error, not a conflict: nothing
        # was written and retrying the same body can never succeed (#5278).
        raise HTTPException(status_code=422, detail=exc.to_detail()) from exc
    except LeaseExpiredError as exc:
        # A heartbeat for a dead epoch is a conflict, not a validation error: the caller must
        # register a fresh epoch rather than keep renewing the expired one (#4598).
        raise HTTPException(status_code=409, detail={"error": str(exc), "expired": True}) from exc
    except service.ImpersonationError as exc:
        log.warning("coordination: %s refused for %s: %s", what, caller.label, exc)
        raise HTTPException(status_code=403, detail={"error": str(exc)}) from exc
    except BriefValidationError as exc:
        raise HTTPException(status_code=422, detail={"error": str(exc)}) from exc
    except RMScriptError as exc:
        log.warning("coordination: %s by %s failed: %s", what, caller.label, exc.error)
        raise HTTPException(status_code=502, detail=exc.to_detail()) from exc
    except service.MissingAgentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log.info("coordination: %s by %s", what, caller.label)
    return result


@router.get("/sessions")
async def get_sessions(
    repo: str | None = Query(default=None, pattern=REPO_PATTERN),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    return await service.sessions(_repo(repo))


@router.post("/sessions/register")
async def post_sessions_register(body: HubSessionRegisterBody, caller: Caller = WRITER) -> dict[str, Any]:
    """Register or heartbeat a hub-local session for cloud lanes and external agents (#4458)."""
    return await _write(lambda: service.register_hub_session(body, caller), caller, "hub session register")


@router.get("/inbox")
async def get_inbox(
    session: str = Query(pattern=SESSION_PATTERN),
    repo: str = Query(default=BOARD_REPO, pattern=REPO_PATTERN),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    return await _bounded(run_in_threadpool(service.inbox, session, _repo(repo) or BOARD_REPO))


@router.post("/presence")
async def post_presence(body: PresenceBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _bounded(
        _write(lambda: service.register_presence(body, caller), caller, "presence register"), write=True
    )


@router.post("/presence/release")
async def post_presence_release(body: ReleaseBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _write(lambda: service.release_presence(body, caller), caller, "presence release")


@router.post("/messages")
async def post_message(body: MessageBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _bounded(_write(lambda: service.send_message(body, caller), caller, "message send"), write=True)


@router.post("/messages/ack")
async def post_message_ack(body: AckBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _write(lambda: service.ack_message(body, caller), caller, "message ack")


@router.get("/claims")
async def get_claim(
    repo: str = Query(pattern=REPO_PATTERN),
    issue: int = Query(gt=0, le=MAX_SQLITE_INTEGER),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    bare = _repo(repo) or ""
    # Default read is the local model. Callers that need a GitHub-confirmed
    # answer use GET /claims/live, which stays on the RM check.
    result = await run_in_threadpool(read_local, bare, issue)
    await claims_shadow.observe(bare, issue, result)
    return result


@router.post("/claims")
async def post_claim(body: ClaimBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _write(lambda: service.claim_issue(body, caller), caller, f"claim {body.repo}#{body.issue}")


@router.post("/claims/release")
async def post_claim_release(body: ClaimReleaseBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _write(lambda: service.release_claim(body, caller), caller, f"release {body.repo}#{body.issue}")


@router.get("/pr-duplicates")
async def get_pr_duplicates(
    repo: str = Query(pattern=REPO_PATTERN),
    issue: int | None = Query(default=None, gt=0),
    branch: str | None = Query(default=None, pattern=BRANCH_PATTERN),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    """Would a PR for ``repo``/``issue``/``branch`` be a twin? Read before ``gh pr create`` (#4966)."""
    if not issue and not branch:
        raise HTTPException(status_code=422, detail={"error": "issue or branch is required"})
    return await _bounded(
        run_in_threadpool(pr_duplicates.find_duplicate_open_prs, _repo(repo) or "", issue=issue, branch=branch)
    )


@router.post("/pr-duplicates/supersede")
async def post_pr_duplicates_supersede(body: TwinSupersedeBody, caller: Caller = WRITER) -> dict[str, Any]:
    """Close the open PRs ``merged_pr`` superseded; nothing is closed unless ``dry_run`` is false (#4966)."""
    try:
        return await _write(
            lambda: pr_duplicates.close_superseded_twins(body.repo, body.merged_pr, dry_run=body.dry_run),
            caller,
            f"supersede twins {body.repo}#{body.merged_pr}",
        )
    except pr_duplicates.TwinClosureError as exc:
        raise HTTPException(status_code=422, detail=exc.to_detail()) from exc
    except pr_duplicates.PrEvidenceUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.to_detail()) from exc


@router.get("/jobs")
async def get_jobs(
    repo: str | None = Query(default=None, pattern=REPO_PATTERN),
    limit: int = Query(default=50, ge=1, le=200),
    include_excluded: bool = Query(default=False),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    return await _bounded(
        run_in_threadpool(
            jobs_mod.list_jobs,
            repo=_repo(repo),
            limit=limit,
            include_excluded=include_excluded,
            budget_seconds=max(0.05, COORDINATION_TIMEOUT - 0.5),
        )
    )


@router.post("/jobs/claim")
async def post_jobs_claim(body: JobClaimBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _write(lambda: service.claim_job(body, caller), caller, f"jobs claim {body.repo}#{body.issue}")


@router.post("/jobs/release")
async def post_jobs_release(body: JobReleaseBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _write(lambda: service.release_job(body, caller), caller, f"jobs release {body.repo}#{body.issue}")


@router.post("/jobs/heartbeat")
async def post_jobs_heartbeat(body: JobHeartbeatBody, caller: Caller = WRITER) -> dict[str, Any]:
    return await _write(lambda: service.heartbeat_job(body, caller), caller, f"jobs heartbeat {body.repo}#{body.issue}")


@router.get("/jobs/releases")
async def get_job_releases(
    since: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=100, ge=1, le=500),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    try:
        job_releases_mod.parse_since(since)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"error": f"since is not ISO-8601: {exc}"}) from exc
    return await run_in_threadpool(job_releases_mod.list_job_releases, since=since, limit=limit)


@router.get("/fleet-efficiency")
async def get_fleet_efficiency(
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    """Read-only fleet efficiency knobs: wake coalescing, brief cap, planned reset (#4562)."""
    from coordination.service import now_iso

    return {**fleet_efficiency_metadata(), "generated_at": now_iso()}


@router.get("/host-lanes")
async def get_host_lanes(_peer: str = Depends(require_coordination_reader)) -> dict[str, Any]:
    """Fleet Home rows: host > repo > lane > PR, plus Unattributed work (#5217)."""
    return await host_lanes_mod.host_lanes()


@router.get("/briefing")
async def get_briefing(
    repo: str | None = Query(default=None, pattern=REPO_PATTERN),
    agent: str | None = Query(default=None, pattern=AGENT_PATTERN),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    return await _bounded(run_in_threadpool(lambda: asyncio.run(build_briefing(_repo(repo), agent))))


def _require_run_repo(caller: Principal, repo_full: str) -> None:
    """Refuse related context for a repo other than the caller's active run (#4947).

    A staff run token carries only its run id, so bind the requested repo to the
    run record. Non-run callers (humans, fleet peers) have no binding and stay on
    the global ``coordination.related.read`` scope, as with ``/briefing``.
    """
    run_id = active_run_id_for_principal(caller.id)
    if not run_id:
        return
    record = get_run_store().get_run(run_id)
    if record is None or not record.repo:
        raise HTTPException(status_code=403, detail={"error": "run is not bound to a repository"})
    if full_repo(record.repo) != repo_full:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "related context is scoped to the active run's repository",
                "repo": full_repo(record.repo),
            },
        )


@router.get("/related")
async def get_related(
    repo: str = Query(pattern=REPO_PATTERN),
    issue: int = Query(gt=0),
    session: str | None = Query(default=None, pattern=SESSION_PATTERN),
    path: Annotated[list[str] | None, Query(max_length=20)] = None,
    out_of_scope: bool = Query(default=False),
    caller: Principal = RELATED_READER,
) -> dict[str, Any]:
    """Related open PR/issue context for one assigned issue (#4947).

    The first lookup in a run/session renders up to five candidates; a repeat
    returns the header alone. ``session`` wins over the caller's active run id;
    with neither there is no counter, so every call renders.
    """
    key = session or active_run_id_for_principal(caller.id) or os.environ.get("FLEET_SESSION") or ""
    target = full_repo(repo)

    def _lookup() -> related_issues.RelatedBlock:
        _require_run_repo(caller, target)
        return related_issues.lookup(
            repo_full=target,
            assigned=issue,
            session=key,
            changed_paths=[item[:512] for item in (path or [])],
            out_of_scope=out_of_scope,
        )

    block = await run_in_threadpool(_lookup)
    return {
        "assigned": block.assigned,
        "text": block.text,
        "items": [
            {"number": item.number, "title": item.title, "kind": item.kind, "reason": item.reason, "path": item.path}
            for item in block.items
        ],
        "header_only": block.header_only,
        "holds_readable": block.holds_readable,
    }


@router.get("/postman/reports")
async def get_postman_reports(
    limit: int = Query(default=10, ge=1, le=postman_runner.REPORT_KEEP),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    """Read-only: the postman runs in dry run only, so ``live`` is always False."""
    reports = await run_in_threadpool(postman_runner.read_reports, None, limit)
    return {"live": False, "reports": reports}


class LaneCheckoutBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=128, pattern=SESSION_PATTERN)
    idempotency_key: str = Field(min_length=1, max_length=128)
    lane_id: str | None = Field(default=None, max_length=64)
    role: str | None = Field(default=None, max_length=64)
    provider: str | None = Field(default=None, max_length=32)
    host: str | None = Field(default=None, max_length=64)
    ttl_sec: int = Field(default=3600, ge=60, le=14400)


class LaneHeartbeatBody(BaseModel):
    checkout_id: str = Field(min_length=1, max_length=64)
    fence_token: int = Field(ge=1)
    session_id: str = Field(min_length=1, max_length=128, pattern=SESSION_PATTERN)
    ttl_sec: int = Field(default=3600, ge=60, le=14400)
    progress: bool = False


class LaneReleaseBody(BaseModel):
    checkout_id: str = Field(min_length=1, max_length=64)
    fence_token: int = Field(ge=1)
    session_id: str = Field(min_length=1, max_length=128, pattern=SESSION_PATTERN)
    reason: str = Field(default="completed", max_length=128)


class LaneForceReleaseBody(BaseModel):
    """Operator release. Exactly one of ``lane_id`` or ``checkout_id`` is required."""

    lane_id: str | None = Field(default=None, max_length=64)
    checkout_id: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="operator force-release", min_length=1, max_length=128)


def _check_lane_session(caller: Caller, session_id: str) -> None:
    """Keep lane checkout writes within the caller's authenticated session namespace."""
    try:
        caller.check_session(session_id)
    except service.ImpersonationError as exc:
        raise HTTPException(status_code=403, detail={"error": str(exc)}) from exc


@router.get("/lane-prompts/catalog")
async def get_lane_prompt_catalog(
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    lanes = await run_in_threadpool(lane_prompts_mod.get_lane_prompt_store().list_catalog)
    return {"lanes": lanes}


@router.get("/lane-prompts/health")
async def get_lane_prompt_health(
    stall_heartbeat_sec: int = 900,
    stall_progress_sec: int = 1800,
    expired_window_sec: int = 86400,
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    return await run_in_threadpool(
        lane_prompts_mod.get_lane_prompt_store().health_summary,
        stall_heartbeat_sec=stall_heartbeat_sec,
        stall_progress_sec=stall_progress_sec,
        expired_window_sec=expired_window_sec,
    )


@router.post("/lane-prompts/checkout")
async def post_lane_prompt_checkout(body: LaneCheckoutBody, caller: Caller = WRITER) -> dict[str, Any]:
    _check_lane_session(caller, body.session_id)
    try:
        return await run_in_threadpool(
            lane_prompts_mod.get_lane_prompt_store().checkout,
            session_id=body.session_id,
            principal=caller.label.removeprefix("principal:"),
            idempotency_key=body.idempotency_key,
            lane_id=body.lane_id,
            role=body.role,
            provider=body.provider,
            host=body.host,
            ttl_sec=body.ttl_sec,
        )
    except lane_prompts_mod.LaneRoleUnavailableError as exc:
        detail: dict[str, Any] = {
            "role_unavailable": True,
            "reason": exc.reason,
            "requested_role": exc.requested_role,
        }
        if exc.assigned_role is not None:
            detail["assigned_role"] = exc.assigned_role
        raise HTTPException(status_code=409, detail=detail) from exc
    except lane_prompts_mod.LaneConflictError as exc:
        raise HTTPException(status_code=409, detail={"error": str(exc)}) from exc


@router.post("/lane-prompts/heartbeat")
async def post_lane_prompt_heartbeat(body: LaneHeartbeatBody, caller: Caller = WRITER) -> dict[str, Any]:
    _check_lane_session(caller, body.session_id)
    try:
        return await run_in_threadpool(
            lane_prompts_mod.get_lane_prompt_store().heartbeat,
            checkout_id=body.checkout_id,
            fence_token=body.fence_token,
            session_id=body.session_id,
            ttl_sec=body.ttl_sec,
            progress=body.progress,
        )
    except lane_prompts_mod.StaleLaneFenceError as exc:
        raise HTTPException(status_code=409, detail={"error": str(exc)}) from exc


@router.post("/lane-prompts/release")
async def post_lane_prompt_release(body: LaneReleaseBody, caller: Caller = WRITER) -> dict[str, Any]:
    _check_lane_session(caller, body.session_id)
    try:
        return await run_in_threadpool(
            lane_prompts_mod.get_lane_prompt_store().release,
            checkout_id=body.checkout_id,
            fence_token=body.fence_token,
            session_id=body.session_id,
            reason=body.reason,
        )
    except lane_prompts_mod.StaleLaneFenceError as exc:
        raise HTTPException(status_code=409, detail={"error": str(exc)}) from exc


@router.post("/lane-prompts/force-release")
async def post_lane_prompt_force_release(
    body: LaneForceReleaseBody,
    caller: Caller = OPERATOR,
) -> dict[str, Any]:
    """Release a dead checkout without the holder's session id or fence token."""
    if not body.lane_id and not body.checkout_id:
        raise HTTPException(status_code=422, detail={"error": "lane_id or checkout_id is required"})
    try:
        return await run_in_threadpool(
            lane_prompts_mod.get_lane_prompt_store().force_release,
            actor=caller.label,
            reason=body.reason,
            lane_id=body.lane_id,
            checkout_id=body.checkout_id,
        )
    except lane_prompts_mod.LaneNotActiveError as exc:
        raise HTTPException(status_code=404, detail={"error": str(exc)}) from exc


class ProviderMarkerSetBody(BaseModel):
    provider: str = Field(min_length=1, max_length=64)
    kind: str = Field(min_length=1, max_length=32)
    until: float | None = None
    ttl_sec: float | None = Field(default=None, ge=1, le=604800)
    reason: str | None = Field(default=None, max_length=512)


@router.get("/provider-markers")
async def get_provider_markers(
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    markers = await run_in_threadpool(provider_markers_mod.list_active_markers)
    return {"markers": markers}


@router.post("/provider-markers")
async def post_provider_marker(body: ProviderMarkerSetBody, caller: Caller = WRITER) -> dict[str, Any]:
    now = time.time()
    if body.until is not None:
        until = float(body.until)
    elif body.ttl_sec is not None:
        until = now + float(body.ttl_sec)
    else:
        raise HTTPException(status_code=422, detail={"error": "until or ttl_sec required"})
    try:
        marker = await run_in_threadpool(
            provider_markers_mod.set_marker,
            body.provider,
            body.kind,
            until=until,
            now=now,
            reason=body.reason,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"error": str(exc)}) from exc
    log.info("coordination: provider marker set by %s for %s (%s)", caller.label, body.provider, body.kind)
    return {"marker": marker}


@router.delete("/provider-markers/{provider}")
async def delete_provider_marker(
    provider: str,
    kind: str | None = Query(default=None, max_length=32),
    caller: Caller = WRITER,
) -> dict[str, Any]:
    try:
        removed = await run_in_threadpool(provider_markers_mod.clear_marker, provider, kind)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"error": str(exc)}) from exc
    log.info("coordination: provider marker cleared by %s for %r (%s)", caller.label, provider, kind)
    return {"removed": removed}


@router.post("/provider-markers/restore")
async def post_provider_marker_restore(caller: Caller = WRITER) -> dict[str, Any]:
    """Run one maintenance tick (expired + recovered clears) and emit audit metadata."""
    node = local_node_name()

    def _run() -> dict[str, Any]:
        return provider_marker_restore_mod.run_provider_marker_restore_tick(
            audit=lambda body: provider_marker_restore_mod.emit_restore_audit(body, node=node),
        )

    payload = await run_in_threadpool(_run)
    log.info(
        "coordination: provider marker restore by %s cleared=%s",
        caller.label,
        payload.get("cleared_total"),
    )
    return payload


# Claims read-model ingest + mirror routes live in their own module but ride this
# router, so docs/coordination-api.md parity (#4596, pinned by
# tests/api/test_coordination_job_board_docs.py) sees them on one surface.
# Spliced as concrete APIRoutes: this Starlette defers include_router to an
# _IncludedRouter stub that neither the parity test nor the app copy resolves.
from routers.claims_mirror import router as _claims_mirror_router  # noqa: E402

router.routes.extend(_claims_mirror_router.routes)
