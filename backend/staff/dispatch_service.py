"""The one staff-dispatch policy shared by ``POST /api/staff/{role}/run`` and the
``staff.dispatch`` action (#1487): consolidation, planning, rate-limit, machine
targeting, peer forwarding, resource admission, dry-run, and fail-closed audit.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import asdict, dataclass, replace
from typing import Any

from fastapi import HTTPException
from identity import Principal, format_caller
from staff.audit import AuditError, record_audit
from staff.barb_lease_fence import BarbClaim, barb_write_fence, is_barb_seat
from staff.budget import BudgetGuard
from staff.rate_limit import check_rate_limit
from staff.run_status import RunStatus, transition
from staff.runner import RunRequest, StaffRunner, get_runner
from staff.store import _now

from staff import claim_guard, consolidation, resource_admission
from staff import fleet as staff_fleet

log = logging.getLogger("dashboard.staff")
DispatchResourceSnapshot = resource_admission.DispatchResourceSnapshot
sample_dispatch_resources = resource_admission.sample_dispatch_resources

_FAILURE_CLASS_BY_STATUS = {
    403: "permission_denied",
    422: "invalid_params",
    429: "rate_limited",
    502: "upstream_error",
    503: "peer_unreachable",
}


@dataclass(frozen=True)
class DispatchCommand:
    """A validated dispatch request, independent of the surface it came from."""

    role: str
    requested_by: str
    provider: str | None = None
    model: str | None = None
    # Internal routing hint used by trusted callers such as CI-fix; never exposed as
    # an unauthenticated provider-selection surface.
    model_tier: str = ""
    repo: str = ""
    issue: int | None = None
    pr: int | None = None
    prompt: str = ""
    machine: str = "local"
    dry_run: bool = False
    work_item_id: str = ""
    on_behalf_of: str = ""
    surface: str = "api"
    thread_id: str = ""
    origin_node: str = ""
    # Dispatch even when the role's budget or the provider's plan window is spent (#1588); audited.
    ignore_budget: bool = False
    # One admitted run per operation (#1796): an Idempotency-Key reservation, or a peer's forward.
    operation_id: str = ""
    # PR lifecycle & subscription policy (#1845 / RD-0)
    pr_lifecycle: str = "arm_and_exit"
    pr_restrictions: tuple[str, ...] = ()  # operator draft/no-arm fence (RM#2712)
    auto_fix: bool = False
    operator_opt_in: bool = False
    wakeups_count: int = 0
    max_wakeups: int = 3
    # RD-1 CI fixes (#1881) target a PR head, not main: the issue premise ("already passes
    # on main") and prompt path-overlap checks do not apply; the per-PR CI-fix lock guards.
    skip_premise_check: bool = False
    # Fix an existing PR: the worktree starts from this branch instead of origin/main (#1881).
    head_ref: str = ""
    # PR head SHA bound at dispatch time for exact-head review barriers (#5021).
    head_sha: str = ""
    # Skill-matching hint for unattended dispatch (#2157); empty means infer from role/repo.
    task_type: str = ""
    standards_extra: str = ""
    requested_skill: str | None = None
    # Force duplicate run/PR: bypasses pre-dispatch open-PR and active-run guards (#2254).
    force_duplicate: bool = False
    # Operator-only (staff.admin) override of a foreign claim:* label / closing PR; needs a reason, audited (#2562).
    force_claim_override: bool = False
    claim_override_reason: str = ""
    execution_mode: str = "local"
    dispatch_origin: str = ""
    strict_provider: bool = False
    authority_code_read_only: bool = False

    def __post_init__(self) -> None:
        if not self.role.strip():
            raise ValueError("a dispatch needs a role")
        if not self.requested_by.strip():
            raise ValueError("a dispatch needs a requested_by principal")

    def forward_body(self) -> dict[str, Any]:
        """The /run body a peer receives (provenance travels in the signed header)."""
        body = asdict(self)
        for key in ("role", "requested_by", "on_behalf_of"):
            body.pop(key)
        if not body["operation_id"]:
            body.pop("operation_id")  # peers on older builds never see an empty field
        if not body["skip_premise_check"]:
            body.pop("skip_premise_check")
        if not body["head_ref"]:
            body.pop("head_ref")
        if not body["model_tier"]:
            body.pop("model_tier")
        if not body.get("force_duplicate"):
            body.pop("force_duplicate", None)
        if not body["force_claim_override"]:
            body.pop("force_claim_override")
            body.pop("claim_override_reason")
        if not body.get("strict_provider"):
            body.pop("strict_provider", None)
        if not body.get("authority_code_read_only"):
            body.pop("authority_code_read_only", None)
        return body

    def run_id(self) -> str:
        """The run id this command admits: derived from ``operation_id`` when given."""
        if not self.operation_id:
            return f"run-{uuid.uuid4().hex[:12]}"
        op = self.operation_id
        return op if op.startswith("run-") else f"run-{op.removeprefix('op-')}"


def failure_class_for(exc: HTTPException) -> str:
    """Map a dispatch refusal onto the action failure taxonomy."""
    if isinstance(exc.detail, dict) and isinstance(exc.detail.get("failure_class"), str):
        return str(exc.detail["failure_class"])
    return _FAILURE_CLASS_BY_STATUS.get(exc.status_code, "dispatch_failed")


def refusal_message(exc: HTTPException) -> str:
    detail = exc.detail
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("detail") or detail)
    return str(detail)


async def _resolve_target(
    runner: StaffRunner,
    machine: str,
    provider: str,
    *,
    role: Any = None,
) -> str:
    """Machine targeting (#1197): ``local`` / this host → local; ``auto`` → least loaded
    online node with the provider installed; a peer name → that peer; unknown → 422."""
    peers = staff_fleet.peer_nodes()
    if machine.strip().lower() == "auto":
        board_view = await staff_fleet.aggregate_board(staff_fleet.local_board(runner), peers)
        if role is not None:
            from staff.failover_dispatch import pick_machine_for_chain
            from staff.provider_failover_config import resolve_failover_chain

            chain = resolve_failover_chain(role, requested_provider=provider)
            chosen = pick_machine_for_chain(board_view, chain, runner.machine)
        else:
            chosen = staff_fleet.choose_machine(board_view, provider, runner.machine)
        return "local" if chosen == runner.machine else chosen
    resolved = staff_fleet.resolve_machine(machine, runner.machine, peers)
    if resolved is None:
        known = ", ".join([runner.machine, *sorted(peers)]) or runner.machine
        raise HTTPException(
            status_code=422,
            detail=f"unknown machine '{machine}' (known: {known}, or 'auto')",
        )
    return resolved


async def _forward(
    target: str,
    cmd: DispatchCommand,
    on_behalf_of: str,
    barb_claim: BarbClaim | None = None,
    caller_str: str = "",
) -> dict[str, Any]:
    principal = caller_str or cmd.requested_by
    with barb_write_fence(barb_claim, surface=cmd.surface, target=f"role:{cmd.role}", principal=principal):
        url = staff_fleet.peer_nodes().get(target)
        if url is None:
            raise HTTPException(status_code=422, detail=f"unknown machine '{target}'")
    try:
        body = cmd.forward_body()
        origin = cmd.origin_node or get_runner().machine
        status, data = await staff_fleet.forward_run(
            url,
            cmd.role,
            body,
            on_behalf_of,
            barb_claim=barb_claim,
            origin_node=origin,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"machine '{target}' unreachable: {exc}") from exc
    if status >= 400:
        raise HTTPException(status_code=status if status < 500 else 502, detail=data.get("detail", data))
    kind = "dry-run" if cmd.dry_run else "dispatch"
    log.info("staff: forwarded %s run for role=%s to %s by %s", kind, cmd.role, target, cmd.requested_by)
    return {**data, "machine": data.get("machine", target), "forwarded_to": target}


def _refuse_if_hold(cmd: DispatchCommand) -> None:
    """409 when an active fleet hold blocks this dispatch slice (issue #2657)."""
    if not cmd.repo:
        return
    from staff.holds import refusal_detail, refuse_dispatch_if_held  # noqa: PLC0415

    hit = refuse_dispatch_if_held(cmd.role, cmd.repo, cmd.prompt)
    if hit is not None:
        log.info("staff: dispatch of %s on %s refused by hold %s", cmd.role, cmd.repo, hit.id)
        raise HTTPException(status_code=409, detail=refusal_detail(hit))


def _refuse_if_excluded(cmd: DispatchCommand) -> None:
    """409 when (repo, issue, declared paths) fall in an active dispatch exclusion.

    Runs before any forward/plan/audit so no run row exists for a refused lane. It
    applies to dry runs too, so a preview tells the caller the lane is owned.
    """
    if not cmd.repo:
        return
    from dispatch_routing import extract_declared_paths  # noqa: PLC0415
    from staff.exclusions import ExclusionsList, refusal_detail  # noqa: PLC0415

    hit = ExclusionsList().blocking(cmd.repo, cmd.issue, extract_declared_paths(cmd.prompt))
    if hit is not None:
        log.info("staff: dispatch of %s on %s#%s refused by exclusion %s", cmd.role, cmd.repo, cmd.issue, hit.id)
        raise HTTPException(status_code=409, detail=refusal_detail(hit))


async def dispatch_staff_run(
    cmd: DispatchCommand, caller: Principal, *, barb_claim: BarbClaim | None = None
) -> dict[str, Any]:
    """Dispatch (or preview) one staff run under the shared policy.

    Pre: ``cmd`` is a valid :class:`DispatchCommand`; ``caller`` is the authenticated
    principal the rate limit and audit are charged to.
    Post: a forwarded call returns the peer's response plus ``forwarded_to``; a dry run
    returns the plan and creates nothing; a real local dispatch writes the ``dispatch``
    audit entry, then the ``queued`` run row, then starts the worker (#1796), so an audit
    outage starts nothing. Any refusal is an ``HTTPException`` raised before a run row
    exists, except ``launch_failed``, which names the run it left ``failed``.
    """
    _refuse_if_excluded(cmd)
    _refuse_if_hold(cmd)

    if not cmd.dry_run and cmd.issue and cmd.repo:
        attempt_block = claim_guard.issue_attempt_blocker(
            get_runner().store,
            role=cmd.role,
            repo=cmd.repo,
            issue=cmd.issue,
        )
        if attempt_block is not None:
            raise HTTPException(status_code=409, detail=attempt_block.to_detail())

    if not cmd.dry_run and not cmd.force_duplicate and cmd.issue and cmd.repo:
        from staff.preflight_duplicate_guard import check_duplicate_pr_or_run

        await check_duplicate_pr_or_run(
            cmd.repo,
            cmd.issue,
            current_run_id=cmd.run_id(),
            check_open_pr=not cmd.force_claim_override,
            check_claim=not cmd.force_claim_override,
        )

    claim_info = await claim_guard.enforce_claim_guard(cmd, caller)

    overlap_session_id: str | None = None

    if not cmd.dry_run and not cmd.skip_premise_check and (cmd.issue or cmd.prompt):
        from dispatch_premise import evaluate_dispatch_premise, log_dispatch_skip
        from dispatch_routing import dispatch_queue_manager, extract_declared_paths, resolve_model_routing

        premise_res = await evaluate_dispatch_premise(
            repository=cmd.repo,
            issue_number=cmd.issue,
            prompt=cmd.prompt,
            check_claim_labels=not claim_guard.enabled(),
            check_open_pr=not (cmd.force_claim_override or cmd.force_duplicate),
        )
        if not premise_res.allowed:
            await log_dispatch_skip(premise_res, cmd.repo, cmd.issue)
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "premise_rejected",
                    "reason": premise_res.reason,
                    "message": premise_res.detail,
                    "comment": premise_res.comment,
                },
            )

        if cmd.repo:
            from dispatch_queue_link import purge_stale_overlap_sessions
            from dispatch_session_policy import role_occupies_paths

            paths = extract_declared_paths(cmd.prompt)
            role_spec = get_runner().roles().get(cmd.role)
            occupies = role_occupies_paths(role_spec)
            purge_stale_overlap_sessions()
            attempt = dispatch_queue_manager.try_dispatch(
                repository=cmd.repo,
                number=cmd.issue,
                prompt=cmd.prompt,
                labels=(),
                declared_paths=paths,
                requested_model=cmd.model or "",
                occupies_paths=occupies,
                role=cmd.role,
                pr_number=cmd.pr,
            )
            if not attempt.dispatched:
                queued = attempt.queued_item
                blocker = queued.blocking_session_id if queued else ""
                block_reason = getattr(queued, "block_reason", "overlapping_paths") if queued else "overlapping_paths"
                if block_reason == "repo_session_cap":
                    detail = {
                        "code": "queued_repo_session_cap",
                        "reason": f"{cmd.repo} is at its concurrent session cap (oldest active session {blocker})",
                        "message": "waiting for a session in this repository to finish",
                    }
                else:
                    what = "same target as" if block_reason == "same_target" else "overlapping paths with"
                    detail = {
                        "code": "queued_overlapping_paths",
                        "reason": f"{what} active session {blocker} on {cmd.repo}",
                        "message": "waiting for active session PR to merge or close",
                    }
                raise HTTPException(status_code=409, detail=detail)
            if attempt.session is not None:
                overlap_session_id = attempt.session.session_id

    overlap_bound_run: list[str | None] = [None]
    try:
        runner = get_runner()
        spec = runner.roles().get(cmd.role)
        resolved_target: str | None = None
        decision = None
        if spec is not None and cmd.repo and consolidation.threshold(spec) is not None:
            decision = await asyncio.to_thread(consolidation.decide, spec, cmd.repo)  # #1213: gh + capacity I/O

        if cmd.pr and (cmd.auto_fix or cmd.pr_lifecycle == "subscribed"):
            from pr_subscription import evaluate_pr_subscription

            sub_decision = evaluate_pr_subscription(
                is_draft=False,
                operator_opt_in=cmd.operator_opt_in,
                wakeups_count=cmd.wakeups_count,
                max_wakeups=cmd.max_wakeups,
            )
            if not sub_decision.allowed:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "pr_subscription_rejected",
                        "reason": sub_decision.reason,
                        "handoff_to_rd1": sub_decision.handoff_to_rd1,
                    },
                )

        # Resolve remote and auto targets after origin-side admission policies but before
        # local planning: only the selected runtime can authoritatively plan its providers.
        if spec is not None and cmd.machine.strip().lower() != "local":
            from staff.provider_failover_config import resolve_failover_chain

            configured_chain = resolve_failover_chain(spec)
            target_provider = cmd.provider or (configured_chain[0].provider if configured_chain else "")
            resolved_target = await _resolve_target(runner, cmd.machine, target_provider, role=spec)
            if resolved_target != "local":
                if cmd.model_tier:
                    raise HTTPException(
                        status_code=422,
                        detail="internal model_tier is supported only for local dispatch",
                    )
                check_rate_limit("dispatches", caller, role=cmd.role)
                origin = cmd.origin_node or runner.machine
                obo_hdr = staff_fleet.sign_on_behalf_of(
                    cmd.requested_by, cmd.surface, cmd.thread_id, origin_node=origin
                )
                forward_cmd = cmd
                if spec.code_read_only and not cmd.authority_code_read_only:
                    forward_cmd = replace(cmd, authority_code_read_only=True)
                return await _forward(resolved_target, forward_cmd, obo_hdr, barb_claim, format_caller(caller))

        req = RunRequest(
            role=cmd.role,
            provider=cmd.provider,
            model=cmd.model,
            model_tier=cmd.model_tier,
            repo=cmd.repo,
            issue=cmd.issue,
            pr=cmd.pr,
            prompt=cmd.prompt,
            machine=cmd.machine,
            requested_by=cmd.requested_by,
            on_behalf_of=cmd.on_behalf_of,
            thread_id=cmd.thread_id,
            work_item_id=cmd.work_item_id,
            consolidation=decision,
            origin_node=cmd.origin_node or (runner.machine if cmd.thread_id else ""),
            pr_lifecycle=cmd.pr_lifecycle,
            pr_restrictions=cmd.pr_restrictions,
            head_ref=cmd.head_ref,
            head_sha=cmd.head_sha,
            task_type=cmd.task_type,
            standards_extra=cmd.standards_extra,
            requested_skill=cmd.requested_skill,
            execution_mode=cmd.execution_mode or "local",
            dispatch_origin=cmd.dispatch_origin,
            barb_bypass_role_repos=is_barb_seat(caller),
            strict_provider=cmd.strict_provider,
            authority_code_read_only=cmd.authority_code_read_only,
        )
        try:
            plan = runner.plan(req)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        from staff.provider_dispatch_preflight import refusal_for_provider_auth  # noqa: PLC0415

        auth_refusal = refusal_for_provider_auth(plan.provider, runner.machine)
        if auth_refusal is not None:
            raise HTTPException(status_code=409, detail=auth_refusal.to_http_detail())
        check_rate_limit("dispatches", caller, role=cmd.role)
        target = resolved_target or await _resolve_target(runner, cmd.machine, plan.provider, role=spec)
        if target != "local":
            origin = cmd.origin_node or runner.machine
            obo_hdr = staff_fleet.sign_on_behalf_of(cmd.requested_by, cmd.surface, cmd.thread_id, origin_node=origin)
            forward_cmd = cmd
            if spec is not None and spec.code_read_only and not cmd.authority_code_read_only:
                forward_cmd = replace(cmd, authority_code_read_only=True)
            return await _forward(target, forward_cmd, obo_hdr, barb_claim, format_caller(caller))
        if cmd.dry_run:
            try:
                record_audit(
                    action="dispatch",
                    target=f"role:{plan.role}",
                    principal=format_caller(caller),
                    on_behalf_of=cmd.on_behalf_of,
                    surface=cmd.surface,
                    thread_id=cmd.thread_id,
                    outcome="dry_run",
                    detail={
                        "repo": plan.repo,
                        "provider": plan.provider,
                        "model": plan.model,
                        "machine": runner.machine,
                        "dry_run": True,
                        **(
                            {"provider_auth_failover": list(plan.provider_auth_skipped)}
                            if plan.provider_auth_skipped
                            else {}
                        ),
                    },
                    fail_closed=False,
                )
            except AuditError as exc:
                log.warning("staff: dry-run dispatch audit skipped: %s", exc)
            out = {"dry_run": True, "plan": plan.to_dict(), "machine": runner.machine, **claim_info}
            if plan.substitution_reason:
                out["requested_provider"] = plan.requested_provider
                out["provider"] = plan.provider
                out["substitution_reason"] = plan.substitution_reason
            return out
        resource_admission.check_dispatch_resource_admission(
            cmd, caller, machine=target, sampler=sample_dispatch_resources
        )
        budget_ok, budget_reason = BudgetGuard(runner.store).can_dispatch(spec, plan.provider)
        if not budget_ok and not cmd.ignore_budget:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "budget_exceeded",
                    "message": f"{budget_reason}; resend with ignore_budget to override",
                },
            )
        run_id = cmd.run_id()
        audit_ctx: dict[str, Any] = {
            "target": f"role:{plan.role}",
            "principal": format_caller(caller),
            "on_behalf_of": cmd.on_behalf_of,
            "surface": cmd.surface,
            "thread_id": cmd.thread_id,
            "request_id": run_id,
            "run_id": run_id,
        }
        from dispatch_routing import resolve_model_routing

        routing = resolve_model_routing(labels=(), prompt=cmd.prompt, requested_model=cmd.model or "")
        try:
            record_audit(
                action="dispatch",
                **audit_ctx,
                outcome="admitted",
                detail={
                    "repo": plan.repo,
                    "target_ref": plan.target_ref,
                    "provider": plan.provider,
                    "tier": routing.tier,
                    "model": plan.model or routing.model,
                    "routing_reason": routing.reason,
                    "machine": runner.machine,
                    **({"force_duplicate": True} if cmd.force_duplicate else {}),
                    **({"operation_id": cmd.operation_id} if cmd.operation_id else {}),
                    **({"ignore_budget": True, "budget_reason": budget_reason} if not budget_ok else {}),
                    **({"claim_check": claim_info["claim_check"]} if claim_info else {}),
                    **(
                        {"provider_auth_failover": list(plan.provider_auth_skipped)}
                        if plan.provider_auth_skipped
                        else {}
                    ),
                },
                fail_closed=True,
            )
        except AuditError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "audit_unavailable", "message": str(exc), "retryable": True},
            ) from exc
        # Barb-authored dispatch: the lease check and the run admission share one critical section, so a
        # takeover cannot land between them (#2734). ``admit`` is synchronous; never await inside the fence.
        try:
            with barb_write_fence(
                barb_claim,
                surface=cmd.surface,
                target=f"role:{plan.role}",
                principal=format_caller(caller),
                audit=audit_ctx,
            ):
                rec, plan, created = runner.admit(req, run_id=run_id)
        except Exception:
            if overlap_session_id:
                from dispatch_routing import dispatch_queue_manager as _dqm  # noqa: PLC0415

                _dqm.release_session(overlap_session_id, outcome="admission_failed")
            raise
        if overlap_session_id and created:
            from dispatch_queue_link import bind_run_session  # noqa: PLC0415

            bind_run_session(rec.id, overlap_session_id)
            overlap_bound_run[0] = rec.id
        auth_skipped = getattr(plan, "provider_auth_skipped", None)
        if created and auth_skipped:
            from staff.failover_dispatch import append_chain_attempt  # noqa: PLC0415

            for row in auth_skipped:
                append_chain_attempt(
                    runner.store,
                    rec.id,
                    provider=str(row.get("provider") or ""),
                    model=None,
                    outcome=str(row.get("outcome") or "auth_expired"),
                )
        if created and plan.substitution_reason:
            from staff.failover_dispatch import append_chain_attempt  # noqa: PLC0415

            substitute_msg = (
                f"requested_provider_substituted: {plan.requested_provider} -> {plan.provider} "
                f"({plan.substitution_reason})"
            )
            runner.store.append_event(rec.id, "requested_provider_substituted", substitute_msg)
            append_chain_attempt(
                runner.store,
                rec.id,
                provider=str(plan.requested_provider or ""),
                model=None,
                outcome="substituted",
            )
        if created and cmd.issue and cmd.repo and claim_info.get("claim_check") != "unavailable":
            applied = await claim_guard.apply_claim(rec.id, cmd.repo, cmd.issue, rec.role)
            if applied:
                runner.store.append_event(
                    rec.id, "claim_label", f"{claim_guard.full_repo(cmd.repo)}#{cmd.issue} {applied}"
                )
        if created:
            from staff.routing_shadow import record_for_run  # noqa: PLC0415

            record_for_run(runner.store, rec)  # shadow advice only (STAFF_ROUTING_MODE=shadow); never reroutes
            try:
                runner.launch(rec, plan)
            except Exception as exc:
                from dispatch_queue_link import release_run_session  # noqa: PLC0415

                release_run_session(rec.id, outcome="launch_failed")
                _record_launch_failure(runner, rec.id, exc, audit_ctx)
                raise HTTPException(
                    status_code=503,
                    detail={"code": "launch_failed", "message": f"worker did not start: {exc}", "run_id": rec.id},
                ) from exc
        log.info(
            "staff: dispatched %s role=%s provider=%s repo=%s target=%s by %s",
            rec.id,
            rec.role,
            rec.provider,
            rec.repo,
            rec.target_ref,
            cmd.requested_by,
        )
        launch_result: dict[str, Any] = {
            "dry_run": False,
            "run": rec.to_dict(),
            "machine": runner.machine,
            **claim_info,
        }
        if plan.substitution_reason:
            launch_result["requested_provider"] = plan.requested_provider
            launch_result["provider"] = plan.provider
            launch_result["substitution_reason"] = plan.substitution_reason
        return launch_result

    finally:
        from dispatch_queue_link import release_unbound_overlap_session  # noqa: PLC0415

        release_unbound_overlap_session(
            overlap_session_id,
            outcome="dispatch_exited",
            bound_run_id=overlap_bound_run[0],
        )


def _record_launch_failure(runner: StaffRunner, run_id: str, exc: Exception, audit_ctx: dict[str, Any]) -> None:
    """Leave an admitted run whose worker never started visibly ``failed`` (#1796)."""
    error = f"worker did not start: {exc}"
    transition(
        runner.store,
        run_id,
        RunStatus.QUEUED,
        RunStatus.FAILED,
        error=error,
        failure_class="launch_failed",
        ended_at=_now(),
    )
    runner.store.append_event(run_id, "failed", error)
    record_audit(action="dispatch", **audit_ctx, outcome="launch_failed", detail={"error": str(exc)}, fail_closed=False)
