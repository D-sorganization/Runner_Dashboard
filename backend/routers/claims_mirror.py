"""Claims read-model routes: HMAC webhook ingest + mirror reads (issue #4596).

Contract lives in ``coordination.claims_mirror`` (store, parse, reconcile).
Auth: the webhook authenticates itself with ``X-Hub-Signature-256`` against
``GITHUB_WEBHOOK_SECRET`` (fail closed when unset) and is listed in the
middleware's CSRF exemption; it never runs ``gh``. Reads are ``require_coordination_reader``.
The periodic reconcile is off unless ``CLAIMS_MIRROR_RECONCILE_ENABLED`` and is
the only surface that touches GitHub (background, off the request path).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from ci_fix_events import GITHUB_WEBHOOK_SECRET_ENV, verify_github_signature
from coordination import claims_check_cache, claims_mirror, service
from coordination.claims_mirror import SOURCE_WEBHOOK, reconcile_once
from coordination.issue_bounds import MAX_SQLITE_INTEGER
from coordination.models import REPO_PATTERN
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from identity import require_coordination_reader
from replay_store import ReplayStore
from routers.repo_query import bare_repo_query as _repo

log = logging.getLogger("dashboard.routers.claims_mirror")
router = APIRouter(prefix="/api/coordination/claims", tags=["coordination", "claims-mirror"])

REPLAY_DB_ENV = "CLAIMS_MIRROR_REPLAY_DB"  # separate from ci-fix: distinct consumer, same deliveries
RECONCILE_ENABLED_ENV = "CLAIMS_MIRROR_RECONCILE_ENABLED"
RECONCILE_INTERVAL_ENV = "CLAIMS_MIRROR_RECONCILE_INTERVAL_S"
DEFAULT_RECONCILE_INTERVAL_S = 900.0

_replay_store: ReplayStore | None = None


def _get_replay_store() -> ReplayStore:
    """Delivery-id dedupe store, opened on first use (env ``CLAIMS_MIRROR_REPLAY_DB``)."""
    global _replay_store
    if _replay_store is None:
        default = Path.home() / ".local" / "share" / "runner-dashboard" / "claims_webhook_replay.db"
        path = Path(os.environ.get(REPLAY_DB_ENV, str(default)))
        _replay_store = ReplayStore(path, ttl_s=86_400, max_entries=50_000)
    return _replay_store


@router.post("/webhook", status_code=202)
async def claims_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: str = Header("", alias="X-GitHub-Event"),
    x_github_delivery: str = Header("", alias="X-GitHub-Delivery"),
) -> dict[str, Any]:
    """Apply a signed GitHub App delivery to the claims mirror (idempotent, replay-safe).

    Post: an authenticated delivery counts as webhook liveness (``note_delivery``)
    even when it changes no row; a redelivered ``X-GitHub-Delivery`` is refused
    before any write, and stale/reordered events are refused by the store.
    """
    body = await request.body()
    secret = os.environ.get(GITHUB_WEBHOOK_SECRET_ENV, "").strip()
    if not secret:
        log.error("claims webhook: %s is not set; rejecting delivery", GITHUB_WEBHOOK_SECRET_ENV)
        raise HTTPException(status_code=503, detail="GitHub webhook secret not configured")
    if not verify_github_signature(body, x_hub_signature_256, secret):
        raise HTTPException(status_code=401, detail="Signature verification failed")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Expected JSON object body")
    if x_github_delivery and not _get_replay_store().claim_once(x_github_delivery):
        return {"accepted": False, "reason": "replayed delivery"}

    store = claims_mirror.get_store()
    now = time.time()
    events = claims_mirror.parse_claim_event(x_github_event, payload)
    applied = 0
    for event in events:
        if store.apply(event, SOURCE_WEBHOOK, now=now) == "applied":
            applied += 1
            claims_check_cache.invalidate(event.repo, event.issue)
    store.note_delivery(now)
    if applied:
        log.info("claims mirror: %d/%d webhook events applied (%s)", applied, len(events), x_github_event)
    return {"accepted": True, "events": len(events), "applied": applied}


@router.get("/live")
async def get_claim_live(
    repo: str = Query(pattern=REPO_PATTERN),
    issue: int = Query(gt=0, le=MAX_SQLITE_INTEGER),
    _peer: str = Depends(require_coordination_reader),
) -> dict[str, Any]:
    """Explicit live refresh (#4597): always asks RM/GitHub, whatever ``CLAIMS_READ_SOURCE`` says."""
    try:
        return await run_in_threadpool(service.check_claim_live, _repo(repo) or "", issue)
    except claims_check_cache.ClaimCheckUnavailable as exc:
        retry = max(1, int(exc.retry_after))
        raise HTTPException(status_code=503, detail=exc.to_detail(), headers={"Retry-After": str(retry)}) from exc


@router.get("/mirror")
async def get_claim_mirror(
    repo: str = Query(pattern=REPO_PATTERN),
    issue: int = Query(gt=0, le=MAX_SQLITE_INTEGER),
    _peer: str = Depends(require_coordination_reader),  # noqa: B008
) -> dict[str, Any]:
    """One mirror row (``found`` + agent/session/source/version/as_of), never a live GitHub read."""
    bare = _repo(repo) or ""
    row = claims_mirror.get_store().get(bare, issue)
    return {"found": False, "repo": bare, "issue": issue} if row is None else {"found": True, **row}


@router.get("/mirror/health")
async def get_claim_mirror_health(
    _peer: str = Depends(require_coordination_reader),  # noqa: B008
) -> dict[str, Any]:
    """Freshness view for #4597 consumers and monitors: lag/failure alerts beyond stated bounds."""
    return claims_mirror.get_store().status()


def claims_mirror_enabled() -> bool:
    return os.environ.get(RECONCILE_ENABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


async def _reconcile_loop() -> None:
    while True:
        await asyncio.sleep(_reconcile_interval_s())
        from coordination.gh_cli import gh_api_json  # noqa: PLC0415

        store = claims_mirror.get_store()
        try:
            await asyncio.to_thread(reconcile_once, store, gh_api_json)
        except Exception as exc:  # noqa: BLE001 — one failed pass must never kill the loop
            log.warning("claims mirror reconcile pass failed: %s", exc)
        status = store.status()
        if not status["ok"]:
            log.error(
                "claims mirror alert %s: lag=%ss failures=%s last_error=%s",
                status["alerts"],
                status["webhook_lag_s"],
                status["consecutive_failures"],
                status["last_error"],
            )


def _reconcile_interval_s() -> float:
    try:
        return max(30.0, float(os.environ.get(RECONCILE_INTERVAL_ENV, "") or DEFAULT_RECONCILE_INTERVAL_S))
    except ValueError:
        return DEFAULT_RECONCILE_INTERVAL_S


def start_claims_mirror_loop() -> asyncio.Task[None] | None:
    """Spawn the periodic reconcile inside the startup capture window (#4596); None when disabled."""
    if not claims_mirror_enabled():
        return None
    return asyncio.create_task(_reconcile_loop())
