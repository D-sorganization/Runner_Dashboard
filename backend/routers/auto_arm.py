# ruff: noqa: B008
"""GitHub webhook and reconcile entry for event-driven auto-arm (#4919).

The webhook authenticates with ``X-Hub-Signature-256`` against
``GITHUB_WEBHOOK_SECRET`` and fails closed when that secret is unset. It is
exempt from the operator CSRF check for that reason. Reconcile is a normal
coordination write. Neither route arms by itself: both call
:class:`auto_arm_worker.AutoArmWorker`, whose only mutation is
``scripts/safe_arm_pr.py``.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from auto_arm_contract import ArmCandidate, candidates_from_github, reconcile_interval_s
from auto_arm_store import AutoArmStore
from auto_arm_worker import ArmCommand, AutoArmWorker, DelegateResult
from ci_fix_events import GITHUB_WEBHOOK_SECRET_ENV, verify_github_signature
from coordination.auth import require_coordination_writer
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger("dashboard.auto_arm.router")

router = APIRouter(tags=["coordination", "auto-arm"])
WEBHOOK_PATH = "/api/coordination/github-events/auto-arm"
_DB_ENV = "AUTO_ARM_DB"
_worker: AutoArmWorker | None = None


class ReconcileCandidate(BaseModel):
    """One sweep fact row. Unknown queue membership stays null."""

    model_config = ConfigDict(extra="ignore")

    event_id: str = Field(min_length=1, max_length=200)
    repo: str = Field(min_length=3, max_length=200)
    pr: int = Field(gt=0)
    head_sha: str = Field(min_length=40, max_length=40)
    mergeable_state: str = ""
    checks_green: bool = False
    draft: bool = False
    is_open: bool = True
    labels_known: bool = True
    hold_labels: list[str] = Field(default_factory=list)
    body: str = ""
    auto_merge_on: bool = False
    in_merge_queue: bool | None = None
    auto_merge_enabled_at: str | None = None
    approved_at: str | None = None
    evicted: bool = False


class ReconcileBody(BaseModel):
    """Candidates for one 10–15 minute durability sweep."""

    model_config = ConfigDict(extra="ignore")

    candidates: list[ReconcileCandidate] = Field(default_factory=list)


def set_worker(worker: AutoArmWorker | None) -> None:
    """Test seam. Production leaves this unset and builds a worker on first use."""
    global _worker
    _worker = worker


def _default_db_path() -> Path:
    raw = os.environ.get(_DB_ENV, "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".local" / "share" / "runner-dashboard" / "auto_arm.db"


def _subprocess_delegate(command: ArmCommand) -> DelegateResult:
    """Run safe_arm_pr.py. Post: no shell and no label arguments."""
    proc = subprocess.run(
        command.argv(),
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    detail = (proc.stdout or proc.stderr or "").strip()[-500:]
    return DelegateResult(proc.returncode == 0, detail, proc.returncode)


def get_worker() -> AutoArmWorker:
    """The process-wide worker. Post: a test override wins over the default."""
    if _worker is not None:
        return _worker
    refusals = os.environ.get("AUTO_ARM_REFUSALS_PATH", "").strip()
    return AutoArmWorker(
        AutoArmStore(_default_db_path()),
        _subprocess_delegate,
        env=os.environ,
        machine=os.environ.get("RUNNER_MACHINE", os.environ.get("COMPUTERNAME", "hub")),
        holder=f"{os.getpid()}",
        refusals_path=Path(refusals) if refusals else None,
    )


def _candidate_from_row(row: ReconcileCandidate) -> ArmCandidate:
    return ArmCandidate(
        event_id=row.event_id,
        repo=row.repo,
        pr=row.pr,
        head_sha=row.head_sha,
        mergeable_state=row.mergeable_state,
        checks_green=row.checks_green,
        draft=row.draft,
        is_open=row.is_open,
        labels_known=row.labels_known,
        hold_labels=tuple(row.hold_labels),
        body=row.body,
        auto_merge_on=row.auto_merge_on,
        in_merge_queue=row.in_merge_queue,
        auto_merge_enabled_at=row.auto_merge_enabled_at,
        approved_at=row.approved_at,
        evicted=row.evicted,
    )


@router.post(WEBHOOK_PATH, status_code=202)
async def auto_arm_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: str = Header("", alias="X-GitHub-Event"),
    x_github_delivery: str = Header("", alias="X-GitHub-Delivery"),
) -> dict[str, Any]:
    """Accept a signed ``pull_request_review`` or ``check_suite`` delivery.

    Post: a bad signature is 401 and a missing secret is 503. Duplicate delivery
    ids do not call the arming script a second time.
    """
    body = await request.body()
    secret = os.environ.get(GITHUB_WEBHOOK_SECRET_ENV, "").strip()
    if not secret:
        log.error("auto-arm webhook: %s is not set; rejecting delivery", GITHUB_WEBHOOK_SECRET_ENV)
        raise HTTPException(status_code=503, detail="GitHub webhook secret not configured")
    if not verify_github_signature(body, x_hub_signature_256, secret):
        raise HTTPException(status_code=401, detail="Signature verification failed")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Expected JSON object body")
    candidates = candidates_from_github(x_github_event, x_github_delivery, payload)
    if not candidates:
        return {"accepted": False, "reason": "event is not an auto-arm trigger", "results": []}
    worker = get_worker()
    results = [worker.handle(candidate).to_dict() for candidate in candidates]
    return {"accepted": True, "results": results}


@router.post("/api/coordination/github-events/auto-arm/reconcile")
async def auto_arm_reconcile(
    body: ReconcileBody,
    _principal: object = Depends(require_coordination_writer),
) -> dict[str, Any]:
    """One durability sweep. The interval is fixed at 10–15 minutes (default 720s)."""
    interval = reconcile_interval_s(os.environ)
    worker = get_worker()
    results = worker.reconcile([_candidate_from_row(row) for row in body.candidates])
    return {"interval_s": interval, "results": [item.to_dict() for item in results]}
