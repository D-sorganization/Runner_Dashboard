"""RD-1 CI-fix launch path (#1881, #1879).

One core, :func:`dispatch_ci_fix`, serves both the operator ``POST /dispatch`` route and the
GitHub webhook. It takes the per-PR lock, routes, builds a bounded prompt, launches through
the staff dispatch path (``staff.dispatch_service.dispatch_staff_run`` with the ``ad-hoc``
role on this node), binds the lock to the launched run and writes the audit row.

:func:`handle_ci_fix_event` turns a parsed webhook event into a dispatch request: it reads
the PR (draft / auto-merge / state) and the failing job's log over REST, applies the
existing eligibility rules and never raises, so a CI-fix failure cannot affect other routes.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal

import ci_fix_dispatch
import gh_client
from cache_utils import cache_set
from ci_fix_attempt_store import global_ci_fix_attempt_store
from ci_fix_dispatch import (
    GLOBAL_CI_FIX_LOCK_MGR,
    NIGHT_WATCH_ROLE,
    _maybe_route_ci_fix_canary,
    build_ci_fix_prompt,
    classify_failure_type,
    evaluate_ci_fix_trigger,
    extract_failing_test_names,
    failure_signature,
    pr_number_from_queue_ref,
    record_ci_fix_audit,
    route_ci_fix,
    truncate_log_tail,
)
from ci_fix_events import ACCEPTED_RUN_CONCLUSIONS, FAILED_CONCLUSIONS, CIFixEvent
from ci_fix_shadow_buckets import shadow_db_path, submit_shadow_sample
from ci_fix_sweep import count_stale_red_prs_without_fix_attempts, select_sweep_candidates
from dashboard_config import ORG
from fastapi import HTTPException
from identity import Principal
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from staff.adapters import available_providers
from staff.dispatch_service import DispatchCommand, dispatch_staff_run

log = logging.getLogger("dashboard.ci_fix_service")

# Route provider ids (``agent_remediation`` naming) → staff adapter ids. ``cursor_cloud`` has no
# local adapter (#2766 item 3: it is a cloud follow-up, not a CLI launch on this node) and
# ``night_watch`` dispatches by role instead of provider, so neither is listed here.
ROUTE_TO_STAFF_PROVIDER = {"claude_code_cli": "claude", "codex_cli": "codex", "antigravity": "antigravity"}
CI_FIX_MODEL_TIER = {"cheap": "routine", "cli": "standard", "strong": "complex"}
CI_FIX_ROLE = "ad-hoc"
# Cache key the Prometheus exporter (``routers/metrics.py``) reads for the stale-red-PR count.
CI_FIX_RED_24H_METRIC_CACHE_KEY = "ci_fix_red_24h_zero_fix_total"
WEBHOOK_PRINCIPAL = Principal(
    id="ci-fix-webhook",
    type="bot",
    name="RD-1 CI-fix (GitHub webhook)",
    scopes=["remediation.dispatch"],
)
MERGE_QUEUE_WORKFLOW = "merge-queue"
# #5305 canary: when the promotion gate passes, routing follows the shadow bucket
# through this map instead of the live classifier's (coarser) failure type. Buckets
# absent here keep the live routing type.
CANARY_BUCKET_FAILURE_TYPE = {
    "runner_infra": "infra",
    "lint_format": "lint",
    "merge_conflict": "conflict",
    "test_failure": "test",
    "type_check": "test",
    "dependency_install": "test",
    "timeout": "test",
}

Launcher = Callable[[DispatchCommand, Principal], Awaitable[dict[str, Any]]]
FailureType = Literal["lint", "test", "security", "spec", "conflict", "unknown"]


class CIFixBusyError(Exception):
    """A CI-fix session already holds this PR's lock."""


class CIFixLaunchUnavailableError(Exception):
    """The routed provider is not installed on this node; nothing was launched."""


class CIFixAttemptCapError(Exception):
    """Per-head or per-PR CI-fix attempt cap reached (#4273)."""


class CIFixStaleHeadError(Exception):
    """The failing workflow run's head SHA does not match the PR's current head (#4273)."""


class BranchSyncRefusedError(Exception):
    """A caller-requested branch sync is not admitted: draft, or no conflict/eviction evidence (#4965)."""


class CIFixDispatchRequest(BaseModel):
    """Flat, validated input of one CI-fix dispatch (DbC for ``POST /dispatch`` and the webhook)."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True, populate_by_name=True)

    repo: str = Field(
        min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$", validation_alias=AliasChoices("repo", "repository")
    )
    pr_number: int = Field(gt=0, validation_alias=AliasChoices("pr_number", "number"))
    kind: Literal["ci_failure", "merge_conflict"] = "ci_failure"
    # The PR head branch the session checks out and pushes to (#1887 review): required, same repo.
    branch: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._/-]+$")
    base_ref: str = Field(default="main", max_length=255)
    workflow_name: str = Field(default="", max_length=200)
    run_id: int | None = None
    log_tail: str = ""
    pr_diff: str = ""
    attempt_number: int | None = Field(default=None, ge=1)
    failure_type: FailureType | None = None
    failing_tests: list[str] | None = None
    conflicting_files: list[str] | None = None
    session_id: str = Field(default="", max_length=200)
    from_queue: bool = False
    head_sha: str = Field(default="", max_length=64)
    allow_strong_escalation: bool = False


def _pr_head_note(branch: str) -> str:
    """Pin the session to the PR head; stored in the prompt, so a retried run keeps it."""
    return "\n".join(
        [
            f"PR head: this worktree starts at `origin/{branch}`. If HEAD is not based on it, run",
            f"`git fetch origin {branch} && git reset --hard origin/{branch}` before editing.",
            f"Push with `git push origin HEAD:{branch}` (never force). Do not open a new pull request:",
            "this fixes the existing one, which overrides the fleet rule to open a PR.",
            "",
        ]
    )


def build_merge_conflict_prompt(repo: str, pr_number: int, branch: str, base_ref: str) -> str:
    """Prompt for a PR the merge queue removed with ``MERGE_CONFLICT`` (#1879)."""
    full = f"{ORG}/{repo}"
    return "\n".join(
        [
            f"Merge-Conflict Task: Repository {full} PR #{pr_number} (Branch: {branch or 'see PR'})",
            "",
            f"The merge queue removed this PR because it conflicts with `{base_ref}`.",
            "",
            "Instructions:",
            f"1. Merge `origin/{base_ref}` into the PR head with a merge commit (do not rebase or force-push).",
            "2. Resolve conflicts. In SPEC.md change-log tables, docs/development/HANDOFF.md and",
            "   docs/development/DEVELOPMENT_LOG.md keep both rows/entries (they are keyed by PR or issue;",
            "   never renumber). Prefer change fragments where the repository has them.",
            "3. Run `python -m scripts.pre_pr` (or the repository's fast checks) and fix only merge fallout.",
            "4. Push once, then re-arm squash auto-merge through Repository_Management's",
            f"   `scripts/automerge_guard.py {full} {pr_number} --arm --strategy squash`.",
            "5. End the session.",
        ]
    )


def _queue_note(repo: str, pr_number: int) -> str:
    return "\n".join(
        [
            "Merge queue: this failure happened in the merge queue, which removed the PR. After pushing,",
            "re-arm squash auto-merge through Repository_Management's",
            f"`scripts/automerge_guard.py {ORG}/{repo} {pr_number} --arm --strategy squash`.",
        ]
    )


def branch_sync_admission(*, draft: bool, mergeable_state: str) -> str:
    """Why the orchestrator must not sync this PR's branch; ``""`` when a sync is admitted (#4965).

    Pre: ``mergeable_state`` is GitHub's REST ``mergeable_state`` for the current head
    (``""`` when GitHub has not computed it yet).
    Post: a draft is never admitted, even with a live conflict; a ready PR is admitted only on a
    live conflict; anything else fails closed, so "keep it fresh" branch churn never dispatches.
    A merge-queue eviction is admitted by its caller, which holds the dequeue proof.
    """
    if draft:
        return "draft_pr_forbidden: never sync a draft PR's branch (mark the PR ready first)"
    if str(mergeable_state).strip().lower() == "dirty":
        return ""
    return (
        "sync_needs_conflict_or_eviction: a ready PR is branch-synced only on a live conflict or a "
        f"merge-queue eviction; mergeable_state={mergeable_state.strip().lower() or 'unknown'}"
    )


async def _direct_branch_sync_refusal(req: CIFixDispatchRequest) -> str:
    """Gate a caller-requested sync on the PR's live state (#4965); fail closed when unreadable.

    Post: ``""`` only when GitHub currently shows this open PR as conflicting with its base.
    """
    target = f"{ORG}/{req.repo}#{req.pr_number}"
    try:
        pr = await gh_client.get(f"/repos/{ORG}/{req.repo}/pulls/{req.pr_number}")
    except Exception as exc:  # noqa: BLE001 - a missing fact is never a licence to sync
        return f"cannot read PR {target} to gate the branch sync: {exc}"
    if not isinstance(pr, dict):
        return f"PR {target} returned no object; cannot gate the branch sync"
    if str(pr.get("state") or "open").lower() != "open":
        return f"PR {target} is not open"
    return branch_sync_admission(draft=bool(pr.get("draft")), mergeable_state=str(pr.get("mergeable_state") or ""))


async def dispatch_ci_fix(
    req: CIFixDispatchRequest,
    caller: Principal,
    *,
    launcher: Launcher | None = None,
) -> dict[str, Any]:
    """Launch one capped CI-fix session for a PR.

    Pre: ``req`` is validated; ``caller`` is the authenticated principal (rate limit, audit).
    A direct ``merge_conflict`` request (not a queue-eviction webhook) is first gated on the
    PR's live state: never a draft, only a real conflict (#4965); ``from_queue`` requests carry
    their dequeue proof and skip the re-read.
    Post: on success exactly one staff run was admitted, the PR lock is bound to it, and one
    audit row names it. On any refusal the lock and attempt reservation are released and nothing
    is audited.
    Raises :class:`CIFixBusyError`, :class:`BranchSyncRefusedError`,
    :class:`CIFixLaunchUnavailableError`, or the staff path's ``HTTPException``.
    """
    if req.kind == "merge_conflict" and not req.from_queue:
        refusal = await _direct_branch_sync_refusal(req)
        if refusal:
            raise BranchSyncRefusedError(refusal)
    locks = GLOBAL_CI_FIX_LOCK_MGR
    session_id = req.session_id or f"ci-fix-{req.repo}-{req.pr_number}"
    if not locks.acquire(req.repo, req.pr_number, session_id=session_id):
        raise CIFixBusyError(f"A CI-fix session is already active for {req.repo}#{req.pr_number}")
    try:
        result = await _route_and_launch(req, caller, session_id, launcher or dispatch_staff_run)
    except BaseException:
        locks.release(req.repo, req.pr_number)
        raise
    staff_run_id = result["staff_run_id"]
    if staff_run_id:
        locks.attach_run(req.repo, req.pr_number, staff_run_id)
    elif result.get("launched_provider") == "cursor_cloud":
        # Cloud handoff has no local staff run to bind; release so the next CI-fix is not blocked (#4278).
        locks.release(req.repo, req.pr_number)
    return result


async def _dispatch_cursor_cloud_handoff(
    req: CIFixDispatchRequest,
    caller: Principal,
    session_id: str,
    *,
    route: Any,
    attempt: int,
    failure_type: str,
    workflow_name: str,
    signature: str,
    failing_tests: list[str],
    canary_decision: Any = None,
) -> dict[str, Any]:
    """Emit a Cursor cloud handoff check-in (#3377 / #4273 E-21) instead of a local CLI launch."""
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from scripts.cursor_cloud_handoff import emit_handoff_checkin

    note = f"CI-fix routed from {caller.id}: workflow={workflow_name or 'unknown'}"
    handoff = emit_handoff_checkin(
        "pr_opened",
        req.repo,
        pr=req.pr_number,
        branch=req.branch,
        note=note[:2000],
    )
    record_ci_fix_audit(
        repo=req.repo,
        pr_number=req.pr_number,
        workflow_name=workflow_name,
        run_id=req.run_id,
        failure_type=failure_type,
        provider="cursor_cloud",
        model=route.model,
        attempt_number=attempt,
        cost_budget=route.cost_budget,
        staff_run_id=f"cursor-handoff:{session_id}",
        effort=route.effort,
        failure_signature=signature,
    )
    log.info(
        "ci-fix: cursor cloud handoff for %s#%d attempt=%d handoff=%s",
        req.repo,
        req.pr_number,
        attempt,
        handoff.get("reason", "ok"),
    )
    return {
        "status": "dispatched",
        "repo": req.repo,
        "pr_number": req.pr_number,
        "route": route.to_dict(),
        "launched_provider": "cursor_cloud",
        "launched_model": route.model,
        "prompt": "",
        "session_id": session_id,
        "failing_tests": failing_tests,
        "failure_type": failure_type,
        "canary": _canary_result(canary_decision) if canary_decision is not None else {},
        "attempt_number": attempt,
        "staff_run_id": "",
        "cursor_handoff": handoff,
    }


async def _resolve_canary(workflow_name: str, log_tail: str) -> Any:
    """Consult the #5305 canary gate off-loop; never raises (legacy fallback inside).

    Production paths: shadow DB via :func:`shadow_db_path`, config/audit beside the
    CI-fix audit file unless ``CI_FIX_CANARY_CONFIG`` / ``CI_FIX_CANARY_AUDIT`` say
    otherwise. The kill-switch env (``CI_FIX_CANARY_ENABLED``) is read by the gate
    on every call, so flipping it takes effect without a restart.
    """
    data_dir = ci_fix_dispatch.DEFAULT_AUDIT_PATH.parent
    return await asyncio.to_thread(
        _maybe_route_ci_fix_canary,
        workflow_name,
        log_tail,
        db_path=shadow_db_path(),
        config_path=Path(os.environ.get("CI_FIX_CANARY_CONFIG") or data_dir / "ci_fix_canary_config.json"),
        audit_path=Path(os.environ.get("CI_FIX_CANARY_AUDIT") or data_dir / "ci_fix_canary_audit.jsonl"),
    )


def _canary_result(decision: Any) -> dict[str, Any]:
    return {
        "route": decision.route,
        "kill_switch_on": decision.kill_switch_on,
        "gate_eligible": decision.gate_eligible,
        "clean_samples": decision.clean_samples,
        "reason_code": decision.reason_code,
        "bucket": decision.bucket,
        "fingerprint": decision.fingerprint,
    }


async def _route_and_launch(
    req: CIFixDispatchRequest, caller: Principal, session_id: str, launcher: Launcher
) -> dict[str, Any]:
    is_conflict = req.kind == "merge_conflict"
    log_tail = truncate_log_tail(req.log_tail, max_lines=200)
    failure_type = (
        "conflict" if is_conflict else (req.failure_type or classify_failure_type(req.workflow_name, log_tail))
    )
    failing_tests = req.failing_tests if req.failing_tests is not None else extract_failing_test_names(log_tail)
    workflow_name = req.workflow_name or (MERGE_QUEUE_WORKFLOW if is_conflict else "")
    signature = failure_signature(workflow_name, failing_tests, failure_type)
    # #5304: shadow only; submitted once a launch succeeded and never read by this dispatch.
    shadow_sample = partial(
        submit_shadow_sample,
        repo=req.repo,
        pr_number=req.pr_number,
        head_sha=req.head_sha,
        run_id=req.run_id,
        workflow_name=workflow_name,
        live_failure_type=failure_type,
        conflict_dispatch=is_conflict,
        log_text=log_tail,
    )
    attempt_store = global_ci_fix_attempt_store()
    cap = attempt_store.reserve_attempt(req.repo, req.pr_number, req.head_sha)
    if not cap.allowed:
        raise CIFixAttemptCapError(cap.reason)
    attempt = req.attempt_number if req.attempt_number is not None else cap.head_attempts
    try:
        # #5305: the kill-switched canary gate is consulted on every dispatch. Only a
        # passing gate (route == "canary") changes routing, via the shadow bucket;
        # switch-off, a blocked gate and any gate error keep the live failure type.
        canary_decision = await _resolve_canary(workflow_name, log_tail)
        effective_failure_type = failure_type
        if canary_decision.route == "canary":
            effective_failure_type = CANARY_BUCKET_FAILURE_TYPE.get(canary_decision.bucket, failure_type)
        route = route_ci_fix(
            effective_failure_type,
            attempt_number=attempt,
            branch=req.branch,
            allow_strong_escalation=req.allow_strong_escalation,
        )
        if is_conflict:
            prompt = build_merge_conflict_prompt(req.repo, req.pr_number, req.branch, req.base_ref)
        else:
            prompt = build_ci_fix_prompt(
                repo=req.repo,
                pr_number=req.pr_number,
                branch=req.branch,
                log_tail=log_tail,
                failing_tests=failing_tests,
                pr_diff=req.pr_diff,
                conflicting_files=req.conflicting_files,
            )
            if req.from_queue:
                prompt = f"{prompt}\n{_queue_note(req.repo, req.pr_number)}\n"
        prompt = f"{_pr_head_note(req.branch)}\n{prompt}"

        if route.provider == "cursor_cloud":
            handed_off = await _dispatch_cursor_cloud_handoff(
                req,
                caller,
                session_id,
                route=route,
                attempt=attempt,
                failure_type=failure_type,
                workflow_name=workflow_name,
                signature=signature,
                failing_tests=failing_tests,
                canary_decision=canary_decision,
            )
            shadow_sample()
            return handed_off

        if route.tier == "infra":
            # #2766 item 4: an infra failure is an ops escalation, not a code fix; it goes to the
            # Night Watch role instead of the CI-fix CLI role, with no forced provider/model.
            cmd = DispatchCommand(
                role=NIGHT_WATCH_ROLE,
                requested_by=f"ci-fix:{caller.id}",
                repo=req.repo,
                pr=req.pr_number,
                prompt=prompt,
                machine="local",
                surface="ci_fix",
                skip_premise_check=True,
                head_ref=req.branch,
            )
        else:
            provider = ROUTE_TO_STAFF_PROVIDER[route.provider]
            installed = available_providers()
            if not installed.get(provider, False):
                raise CIFixLaunchUnavailableError(
                    f"Routed CI-fix provider {provider!r} is not installed on this node "
                    f"(available: {', '.join(sorted(k for k, v in installed.items() if v)) or 'none'})"
                )
            cmd = DispatchCommand(
                role=CI_FIX_ROLE,
                requested_by=f"ci-fix:{caller.id}",
                provider=provider,
                model=route.model,
                model_tier=CI_FIX_MODEL_TIER[route.tier],
                repo=req.repo,
                pr=req.pr_number,
                prompt=prompt,
                machine="local",
                surface="ci_fix",
                skip_premise_check=True,
                head_ref=req.branch,
            )
        launched = await launcher(cmd, caller)
        shadow_sample()
        run = launched.get("run") or {}
        staff_run_id = str(run.get("id") or "")
        launched_provider = str(run.get("provider") or route.provider)
        launched_model = str(run.get("model") or route.model)
        record_ci_fix_audit(
            repo=req.repo,
            pr_number=req.pr_number,
            workflow_name=workflow_name,
            run_id=req.run_id,
            failure_type=failure_type,
            provider=launched_provider,
            model=launched_model,
            attempt_number=attempt,
            cost_budget=route.cost_budget,
            staff_run_id=staff_run_id,
            effort=route.effort,
            failure_signature=signature,
        )
        log.info(
            "ci-fix: dispatched %s#%d attempt=%d route=%s run=%s",
            req.repo,
            req.pr_number,
            attempt,
            route.tier,
            staff_run_id,
        )
        return {
            "status": "dispatched",
            "repo": req.repo,
            "pr_number": req.pr_number,
            "route": route.to_dict(),
            "launched_provider": launched_provider,
            "launched_model": launched_model,
            "prompt": prompt,
            "session_id": session_id,
            "failing_tests": failing_tests,
            "failure_type": failure_type,
            "canary": _canary_result(canary_decision),
            "attempt_number": attempt,
            "staff_run_id": staff_run_id,
        }
    except BaseException:
        if cap.reservation_id is not None:
            attempt_store.release_reserved_attempt(cap.reservation_id)
        raise


# ─── webhook → dispatch ──────────────────────────────────────────────────────


async def fetch_run_log_tail(full_repo: str, run_id: int) -> str:
    """Last ≤200 lines of the first failed job of a run; ``""`` when unavailable (best-effort)."""
    try:
        jobs = await gh_client.get(f"/repos/{full_repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=50")
        failed = [j for j in jobs.get("jobs", []) if str(j.get("conclusion") or "") in FAILED_CONCLUSIONS]
        if not failed:
            return ""
        text = await gh_client.get_text(f"/repos/{full_repo}/actions/jobs/{failed[0]['id']}/logs")
    except Exception as exc:  # noqa: BLE001 - a missing log never blocks the dispatch
        log.warning("ci-fix: no log tail for %s run %s: %s", full_repo, run_id, exc)
        return ""
    return truncate_log_tail(f"[job: {failed[0].get('name', '')}]\n{text}", max_lines=200)


async def _find_queue_run(event: CIFixEvent) -> dict[str, Any] | None:
    """The newest failed ``merge_group`` run for this PR (a dequeue carries no run id)."""
    try:
        data = await gh_client.get(
            f"/repos/{event.full_repo}/actions/runs?event=merge_group&status=failure&per_page=20"
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("ci-fix: cannot list merge-group runs for %s: %s", event.full_repo, exc)
        return None
    for run in data.get("workflow_runs", []):
        if pr_number_from_queue_ref(str(run.get("head_branch") or "")) == event.pr_number:
            return dict(run)
    return None


async def _cancelled_run_is_superseded(full_repo: str, workflow_name: str, head_sha: str, run_id: int) -> bool:
    """Whether a newer run of ``workflow_name`` exists for ``head_sha`` (#2766 item 1).

    Fails open (not superseded) when GitHub is unreachable: dispatching one fix session for a
    cancel that turns out to have been a genuine supersession is cheaper than silently
    dropping a real failure because the API was briefly down.
    """
    try:
        data = await gh_client.get(f"/repos/{full_repo}/actions/runs?head_sha={head_sha}&per_page=20")
    except Exception as exc:  # noqa: BLE001
        log.warning("ci-fix: cannot check for a newer run of %s@%s: %s", workflow_name, head_sha, exc)
        return False
    for run in data.get("workflow_runs", []):
        if str(run.get("name") or "") == workflow_name and int(run.get("id") or 0) > run_id:
            return True
    return False


async def _ci_failure_request(event: CIFixEvent) -> CIFixDispatchRequest | str:
    """Request for a failing run (PR or merge-queue), or the reason it is not eligible."""
    run_id, workflow_name = event.run_id, event.workflow_name
    if event.kind == "queue_checks_failed":
        run = await _find_queue_run(event)
        if run is not None:
            run_id, workflow_name = int(run["id"]), str(run.get("name") or "")
    pr: dict[str, Any] = {}
    try:
        pr = await gh_client.get(f"/repos/{event.full_repo}/pulls/{event.pr_number}")
    except Exception as exc:  # noqa: BLE001
        if not event.from_queue:
            return f"cannot read PR {event.full_repo}#{event.pr_number} to rule out a draft: {exc}"
    if pr and str(pr.get("state") or "open") != "open":
        return f"PR {event.full_repo}#{event.pr_number} is not open"
    head_obj = pr.get("head")
    head: dict[str, Any] = head_obj if isinstance(head_obj, dict) else {}
    pr_head_sha = str(head.get("sha") or "")
    if (
        event.kind == "ci_failure"
        and event.head_sha
        and pr_head_sha
        and not event.from_queue
        and event.head_sha != pr_head_sha
    ):
        return (
            f"workflow run head_sha {event.head_sha[:7]} does not match PR head {pr_head_sha[:7]}; "
            "skipping stale-head CI fix"
        )
    head_repo = str((head.get("repo") or {}).get("full_name") or event.head_repo)
    if head_repo and head_repo.lower() != event.full_repo.lower():
        return f"PR {event.full_repo}#{event.pr_number} comes from fork {head_repo}; its head cannot be pushed to"
    # A merge-group run's head is the temporary queue ref, never the PR branch.
    fallback = "" if pr_number_from_queue_ref(event.head_branch) else event.head_branch
    branch = str(head.get("ref") or fallback)
    if not branch:
        return f"cannot resolve the head branch of PR {event.full_repo}#{event.pr_number}"
    # A queued PR has merge intent by construction; elsewhere auto-merge must be armed.
    facts = {
        "number": event.pr_number,
        "is_draft": bool(pr.get("draft")) if pr else bool(event.is_draft),
        "auto_merge_armed": event.from_queue or bool(pr.get("auto_merge")),
    }
    # Only a real ``ci_failure`` event carries a run conclusion/head SHA; a dequeue event's
    # own ``conclusion`` field is the (non-run) dequeue reason, so it is always treated as a
    # failure, as before.
    is_run_event = event.kind == "ci_failure" and event.conclusion in ACCEPTED_RUN_CONCLUSIONS
    conclusion = event.conclusion if is_run_event else "failure"
    head_sha = event.head_sha if event.kind == "ci_failure" else ""
    superseded = False
    if conclusion == "cancelled" and run_id and head_sha:
        superseded = await _cancelled_run_is_superseded(event.full_repo, workflow_name, head_sha, run_id)
    decision = evaluate_ci_fix_trigger(
        {
            "conclusion": conclusion,
            "workflow_name": workflow_name,
            "repository": event.repo,
            "run_id": run_id,
            "head_branch": event.head_branch,
            "head_sha": head_sha,
            "superseded_by_newer_run": superseded,
            "pull_requests": [facts],
        },
        lock_manager=GLOBAL_CI_FIX_LOCK_MGR,
    )
    if not decision.eligible:
        return decision.reason
    return CIFixDispatchRequest(
        repo=event.repo,
        pr_number=event.pr_number,
        branch=branch,
        base_ref=event.base_ref or "main",
        workflow_name=workflow_name,
        run_id=run_id,
        log_tail=await fetch_run_log_tail(event.full_repo, run_id) if run_id else "",
        from_queue=event.from_queue,
        head_sha=pr_head_sha or (event.head_sha if event.kind == "ci_failure" else ""),
    )


def _merge_conflict_request(event: CIFixEvent) -> CIFixDispatchRequest | str:
    if event.is_draft:
        return "Auto-fix is disabled on draft PRs (RD-0)"
    if event.pr_state and event.pr_state != "open":
        return f"PR {event.full_repo}#{event.pr_number} is not open"
    if event.head_repo and event.head_repo.lower() != event.full_repo.lower():
        return f"PR {event.full_repo}#{event.pr_number} comes from fork {event.head_repo}; its head cannot be pushed to"
    if not event.head_branch:
        return f"cannot resolve the head branch of PR {event.full_repo}#{event.pr_number}"
    return CIFixDispatchRequest(
        repo=event.repo,
        pr_number=event.pr_number,
        kind="merge_conflict",
        branch=event.head_branch,
        base_ref=event.base_ref or "main",
        from_queue=True,
    )


async def handle_ci_fix_event(event: CIFixEvent, *, launcher: Launcher | None = None) -> dict[str, Any]:
    """Dispatch at most one CI fix for a webhook event. Never raises (orthogonality)."""
    target = f"{event.full_repo}#{event.pr_number}"
    try:
        if event.kind == "queue_checks_failed" and event.is_draft:
            req: CIFixDispatchRequest | str = "Auto-fix is disabled on draft PRs (RD-0)"
        elif event.kind == "merge_conflict":
            req = _merge_conflict_request(event)
        else:
            req = await _ci_failure_request(event)
        if isinstance(req, str):
            log.info("ci-fix: skipped %s (%s): %s", target, event.kind, req)
            return {"dispatched": False, "reason": req}
        result = await dispatch_ci_fix(req, WEBHOOK_PRINCIPAL, launcher=launcher)
    except CIFixBusyError as exc:
        log.info("ci-fix: skipped %s: %s", target, exc)
        return {"dispatched": False, "reason": str(exc)}
    except CIFixAttemptCapError as exc:
        log.info("ci-fix: attempt cap for %s: %s", target, exc)
        return {"dispatched": False, "reason": str(exc)}
    except HTTPException as exc:
        log.warning("ci-fix: staff dispatch refused %s: %s", target, exc.detail)
        return {"dispatched": False, "reason": f"staff dispatch refused: {exc.detail}"}
    except Exception as exc:  # noqa: BLE001 - includes CIFixLaunchUnavailableError and GitHub outages
        log.warning("ci-fix: event for %s not dispatched: %s", target, exc)
        return {"dispatched": False, "reason": str(exc)}
    return {"dispatched": True, "staff_run_id": result["staff_run_id"], "route": result["route"]}


# ─── sweep (#2766 item 2) ─────────────────────────────────────────────────────

PRFactsProvider = Callable[[], Awaitable[list[dict[str, Any]]]]


async def run_ci_fix_sweep(
    repo: str,
    *,
    pr_provider: PRFactsProvider,
    launcher: Launcher | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Cron-style 30-minute sweep: dispatch a fix for every red, armed, unlocked PR (#2766 item 2).

    ``pr_provider`` returns open PR facts for ``repo``: ``number``, ``repo``, ``branch``,
    ``is_draft``, ``auto_merge_armed``, ``red_since`` (ISO timestamp or ``None``), ``labels``,
    ``workflow_name``, ``run_id``. This keeps the sweep's decision logic
    (:func:`ci_fix_sweep.select_sweep_candidates`) identical whether the facts came from a
    live GitHub poll or a scheduled caller's own cache.

    Post: every selected candidate gets exactly one dispatch attempt — never silently skipped
    without an entry in ``skipped`` — and the red>24h/zero-fix-round metric is refreshed for
    the Prometheus exporter.
    """
    at = now or datetime.now(UTC)
    prs = await pr_provider()
    candidates = select_sweep_candidates(prs, now=at, lock_manager=GLOBAL_CI_FIX_LOCK_MGR)
    dispatched: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for pr in candidates:
        req = CIFixDispatchRequest(
            repo=str(pr.get("repo") or repo),
            pr_number=int(pr["number"]),
            branch=str(pr.get("branch") or ""),
            workflow_name=str(pr.get("workflow_name") or ""),
            run_id=pr.get("run_id"),
            from_queue=False,
        )
        try:
            result = await dispatch_ci_fix(req, WEBHOOK_PRINCIPAL, launcher=launcher)
            dispatched.append({"repo": req.repo, "pr_number": req.pr_number, "staff_run_id": result["staff_run_id"]})
        except CIFixBusyError as exc:
            skipped.append({"repo": req.repo, "pr_number": req.pr_number, "reason": str(exc)})
        except Exception as exc:  # noqa: BLE001 - one PR's refusal never blocks the rest of the sweep
            log.warning("ci-fix sweep: %s#%d not dispatched: %s", req.repo, req.pr_number, exc)
            skipped.append({"repo": req.repo, "pr_number": req.pr_number, "reason": str(exc)})

    stale = count_stale_red_prs_without_fix_attempts(prs, now=at)
    cache_set(CI_FIX_RED_24H_METRIC_CACHE_KEY, {"count": stale, "generated_at": at.isoformat()})
    return {"dispatched": dispatched, "skipped": skipped, "candidates": len(candidates), "red_24h_zero_fix": stale}
