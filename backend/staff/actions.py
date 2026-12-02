"""Action proposals registry, approval policies, execution, and verification (SC-B6, Issue #1313).

Provides:
- ActionRegistry and standard action catalogue
- Risk-based approval policy checks (medium: staff.approve; high/critical/owner-only: owner) and the
  action's ``required_scope``; only an ``approved`` proposal executes (#1485). Read/low actions are
  auto-executed only by the maintenance detector (``can_auto_execute``), never through a proposal.
- Replay and 24-hour expiry protection
- Role permission gates (proposing role must be authorized)
- Post-execution verification and audit logging (SC-A8, SC-B7)
"""

from __future__ import annotations

import datetime as _dt
import hmac
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from identity import Principal, format_caller
from staff.action_executors import BOARD_PROPOSAL_ROLE, CODE_REQUEST_OWNER_ROLE, register_standard_actions
from staff.approval_authority import (  # noqa: F401 - is_owner / is_proposal_expired stay importable from here
    ActionRiskClass,
    ApprovalAuthority,
    evaluate_approval_authority,
    is_owner,
    is_proposal_expired,
    params_hash,
)
from staff.conversation_models import ActionProposalRecord
from staff.conversations import get_conversation_store
from staff.maintenance import register_maintenance_actions
from staff.work_request_executors import register_work_request_actions

from staff.roles import RoleSpec, load_roles

if TYPE_CHECKING:
    from staff.audit import StaffAuditStore
    from staff.conversations import ConversationStore

UTC = getattr(_dt, "UTC", _dt.UTC)
datetime = _dt.datetime
log = logging.getLogger("dashboard.staff.actions")


class ActionError(Exception):
    """Base error for action operations."""


class ProposalExpiredError(ActionError):
    """Raised when an action proposal has expired (age > 24 hours)."""


class ProposalReplayError(ActionError):
    """Raised when an action proposal cannot be executed due to terminal/invalid state."""


class ProposalNotApprovedError(ProposalReplayError):
    """Raised when execution is requested for a proposal that has no approved decision."""


class ParamsHashRequiredError(ActionError):
    """Raised when an approval or execution carries no reviewed-parameter hash (HTTP 428)."""


class ParamsHashMismatchError(ActionError):
    """Raised when the reviewed-parameter hash differs from the stored proposal's (HTTP 409)."""


class ParamsHashUnavailableError(ActionError):
    """Raised when a proposal's parameters cannot be canonically hashed (HTTP 422)."""


class RolePermissionDeniedError(ActionError):
    """Raised when a proposing role is not permitted to trigger the action."""


@dataclass
class ActionResult:
    """Outcome of an action execution."""

    success: bool
    result: Any = None
    run_id: str | None = None
    error: str | None = None
    failure_class: str | None = None
    verification_ok: bool = True
    verification_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "result": self.result,
            "run_id": self.run_id,
            "error": self.error,
            "failure_class": self.failure_class,
            "verification_ok": self.verification_ok,
            "verification_message": self.verification_message,
        }


@dataclass
class ActionContext:
    """Execution context provided to action executors and verifiers."""

    thread_id: str = ""
    message_id: str = ""
    proposal_id: str = ""
    proposing_role: str = ""
    caller: Principal | None = None
    store: ConversationStore | None = None
    audit_store: StaffAuditStore | None = None
    dry_run: bool = False


@dataclass(frozen=True)
class ActionDefinition:
    """Allowlisted action specification."""

    name: str
    description: str
    params_schema: dict[str, Any] = field(default_factory=dict)
    required_scope: str = "staff.dispatch"
    risk_class: str = ActionRiskClass.MEDIUM
    executor: Callable[[dict[str, Any], ActionContext], ActionResult] = field(
        default_factory=lambda: lambda p, c: ActionResult(success=True)
    )
    verifier: Callable[[ActionResult, dict[str, Any], ActionContext], tuple[bool, str]] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "params_schema": dict(self.params_schema),
            "required_scope": self.required_scope,
            "risk_class": self.risk_class,
        }


class ActionRegistry:
    """Thread-safe registry of allowlisted staff conversation actions."""

    def __init__(self) -> None:
        self._actions: dict[str, ActionDefinition] = {}

    def register(self, action: ActionDefinition) -> None:
        self._actions[action.name] = action

    def get(self, name: str) -> ActionDefinition | None:
        return self._actions.get(name)

    def list_actions(self) -> list[ActionDefinition]:
        return sorted(self._actions.values(), key=lambda a: a.name)


ACTION_REGISTRY = ActionRegistry()


def registered_risk(action_name: str) -> str:
    """The registry's risk class for ``action_name``; ``high`` when it is not registered.

    Risk is never taken from a caller, a model reply or a detection (#1344, #1485).
    """
    action = ACTION_REGISTRY.get(action_name)
    return action.risk_class if action else ActionRiskClass.HIGH


def can_auto_execute(action: ActionDefinition, role_name: str, caller: Principal | None) -> bool:
    """Check if action can auto-execute without human approval (read/low only)."""
    return action.risk_class in (ActionRiskClass.READ, ActionRiskClass.LOW)


def check_approval_policy(
    action: ActionDefinition | None,
    prop: ActionProposalRecord,
    approver: Principal,
) -> None:
    """Enforce risk-based approval policy gates (thin wrapper over the shared evaluator, #1807)."""
    verdict = evaluate_approval_authority(action, prop, approver, include_state=False)
    if verdict.allowed:
        return
    raise_for_denial(verdict)


def raise_for_denial(verdict: ApprovalAuthority) -> None:
    """Raise the exception type execution has always used for ``verdict`` (a denial)."""
    if verdict.code == "expired":
        raise ProposalExpiredError(verdict.reason)
    raise PermissionError(verdict.reason)


_MAINTENANCE_ACTIONS = frozenset(
    {
        "runner.start",
        "runner.stop",
        "runner.restart",
        "runner.scale",
        "fleet.node_up",
        "fleet.node_down",
        "queue.purge_stale",
        "run.cancel",
        "run.rerun",
        "queue.diagnose",
        "host.vhdx_compact",
        "dashboard.restart",
    }
)


def check_role_permission(
    action: ActionDefinition | None,
    role_name: str | None,
    role_spec: RoleSpec | None = None,
) -> bool:
    """Return True if role_name is authorized to propose/trigger the action."""
    if role_name is None:
        return False
    if not role_name or role_name.lower() in ("barb", "user", "operator", "owner"):
        return True

    act_name = action.name if action else ""
    if role_name == "maintenance" and (act_name.startswith("maintenance.") or act_name in _MAINTENANCE_ACTIONS):
        return True

    # The Board's chair may also convene it; approval stays with the owner (#1773).
    if role_name == BOARD_PROPOSAL_ROLE and act_name in (
        "board.propose",
        "board.convene",
        "submit_proposal",
        "staff.dispatch",
    ):
        return True

    # The role schema has no allowed_actions key, so the owner role is granted by name (#1665).
    if role_name == CODE_REQUEST_OWNER_ROLE and act_name.startswith("code_request."):
        return True

    spec = role_spec or load_roles().get(role_name)
    if not spec:
        return False

    perms = spec.permissions or {}
    allowed = set(perms.get("allowed_actions") or perms.get("actions") or [])
    fleet_acts = set(spec.fleet_actions)

    if "*" in allowed or "*" in fleet_acts or act_name in allowed or act_name in fleet_acts:
        return True

    for pat in allowed | fleet_acts:
        if pat.endswith(".*") and act_name.startswith(pat[:-2] + "."):
            return True

    if act_name == "notify_user" and perms.get("notify_user", False):
        return True
    if act_name == "open_pr" and perms.get("open_pr", False):
        return True
    if act_name == "claim_issue" and perms.get("lease", False):
        return True

    role_tools = set(spec.tools)
    if isinstance(spec.chat, dict):
        role_tools |= set(spec.chat.get("tools") or [])

    if act_name in role_tools:
        return True

    if act_name in ("board.propose", "submit_proposal") and (
        "submit_proposal" in role_tools
        or "board.propose" in role_tools
        or spec.reports_to == BOARD_PROPOSAL_ROLE
        or bool(spec.scope.get("proposals_per_run"))
    ):
        return True

    if act_name in ("staff.dispatch", "staff.review_pr") and perms.get("can_dispatch", True) and not allowed:
        return True

    return False


def _result_thread(s: ConversationStore, prop: ActionProposalRecord) -> str:
    """The thread to post the result to, or ``""`` when the proposal has none or it is gone."""
    if prop.thread_id and s.get_thread(prop.thread_id) is None:
        log.warning("proposal %s: origin thread %s does not exist; result not posted", prop.id, prop.thread_id)
        return ""
    return prop.thread_id


def _post_result(s: ConversationStore, thread_id: str, *, body_md: str, meta: dict[str, Any]) -> None:
    """Post an ``action_result`` message and publish it, so an open Console shows it (#1547)."""
    from staff.thread_bus import get_thread_bus  # noqa: PLC0415

    msg = s.add_message(
        thread_id=thread_id, author_kind="system", author="system", kind="action_result", body_md=body_md, meta=meta
    )
    get_thread_bus().publish_message_sync(thread_id, msg.to_dict())


def proposing_role_of(s: ConversationStore, prop: ActionProposalRecord) -> str | None:
    """Resolve stored authorship. None means an unattributable conversation proposal."""
    msg = s.get_message(prop.message_id)
    if msg is None:
        # The assistant mirrors operator approvals without a conversation thread.
        return None if prop.thread_id else ""
    if msg.thread_id != prop.thread_id or not msg.author.strip():
        return None
    if msg.author_kind == "user":
        return ""
    if msg.author_kind == "role":
        return msg.author
    return None


def stored_params_hash(s: ConversationStore, proposal_id: str) -> str:
    """The canonical hash of the STORED proposal, for internal callers that approve without a preview.

    Same function as the preview's (``params_hash``); it never skips the check, it computes the
    expected value server-side. Pre: the proposal exists.
    """
    prop = s.get_proposal(proposal_id)
    if prop is None:
        raise ProposalReplayError(f"Proposal {proposal_id} not found")
    return compute_params_hash(prop)


def compute_params_hash(prop: ActionProposalRecord) -> str:
    """Hash of ``prop``'s action and params; :class:`ParamsHashUnavailableError` when they cannot be serialised."""
    try:
        return params_hash(prop.action, prop.params)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ParamsHashUnavailableError(f"Proposal {prop.id}: parameters cannot be hashed ({exc})") from exc


def verify_params_hash(prop: ActionProposalRecord, reviewed_hash: str | None) -> None:
    """Raise unless ``reviewed_hash`` is the hash of ``prop``'s stored action and params (no state change)."""
    if not reviewed_hash:
        raise ParamsHashRequiredError(f"Proposal {prop.id}: params_hash is required to approve or execute")
    if not hmac.compare_digest(reviewed_hash.encode(), compute_params_hash(prop).encode()):
        raise ParamsHashMismatchError(f"Proposal {prop.id}: parameters changed since they were reviewed")


def execute_proposal(
    proposal_id: str,
    approver: Principal,
    store: ConversationStore | None = None,
    audit_store: StaffAuditStore | None = None,
    approve: bool = False,
    *,
    params_hash: str,
) -> ActionResult:
    """Execute a proposal with policy checks, verifier, and audit trails.

    Pre: the proposal is ``approved`` — or ``proposed`` with ``approve=True``, which records
    ``approver``'s decision once every policy check has passed. A ``failed`` proposal needs an
    explicit retry decision first. Otherwise :class:`ProposalNotApprovedError` is raised and
    nothing runs. ``params_hash`` (required, #1807) is the hash the reviewer saw; it is verified
    against the stored proposal before any state change (:class:`ParamsHashRequiredError` /
    :class:`ParamsHashMismatchError`). Internal callers pass :func:`stored_params_hash`.
    """
    s = store or get_conversation_store()
    a_store = audit_store or getattr(s, "_audit_store", None)
    prop = s.get_proposal(proposal_id)
    if not prop:
        raise ProposalReplayError(f"Proposal {proposal_id} not found")
    thread = s.get_thread(prop.thread_id) if prop.thread_id else None
    if thread is not None and thread.epoch != prop.epoch:
        raise ProposalReplayError(
            f"Proposal {proposal_id} belongs to stale thread epoch {prop.epoch}; current epoch is {thread.epoch}"
        )
    verify_params_hash(prop, params_hash)

    if is_proposal_expired(prop):
        if prop.state == "proposed":
            s.transition_proposal_state(
                proposal_id,
                "expired",
                reason="Expired after 24h",
                audit_store=a_store,
            )
        raise ProposalExpiredError(f"Proposal {proposal_id} has expired (exceeded 24h TTL)")

    if prop.state in ("denied", "expired", "done"):
        raise ProposalReplayError(f"Proposal {proposal_id} is in terminal state '{prop.state}' and cannot be executed")
    if not (prop.state == "approved" or (approve and prop.state == "proposed")):
        raise ProposalNotApprovedError(
            f"Proposal {proposal_id} is '{prop.state}'; only an approved proposal executes "
            "(decide first; a failed proposal needs a retry decision)"
        )

    action_def = ACTION_REGISTRY.get(prop.action)
    if not action_def:
        s.transition_proposal_state(
            proposal_id,
            "failed",
            reason=f"Unknown action '{prop.action}'",
            audit_store=a_store,
        )
        return ActionResult(
            success=False,
            error=f"Action '{prop.action}' not registered",
            failure_class="unknown_action",
        )

    proposing_role = proposing_role_of(s, prop)
    if not check_role_permission(action_def, proposing_role):
        reason = f"Role '{proposing_role or 'unknown'}' is not permitted to invoke '{prop.action}'"
        s.transition_proposal_state(
            proposal_id,
            "failed",
            reason=reason,
            audit_store=a_store,
        )
        raise RolePermissionDeniedError(reason)

    check_approval_policy(action_def, prop, approver)
    if prop.state == "proposed":
        s.decide_proposal(proposal_id, "approved", decided_by=format_caller(approver), audit_store=audit_store)

    s.transition_proposal_state(
        proposal_id,
        "executing",
        decided_by=format_caller(approver),
        audit_store=a_store,
    )

    ctx = ActionContext(
        thread_id=prop.thread_id,
        message_id=prop.message_id,
        proposal_id=prop.id,
        proposing_role=proposing_role or "",
        caller=approver,
        store=s,
        audit_store=a_store,
    )

    try:
        res = action_def.executor(prop.params, ctx)
    except Exception as exc:  # noqa: BLE001
        log.exception("Action execution raised exception: %s", exc)
        res = ActionResult(success=False, error=str(exc), failure_class="execution_exception")

    if res.success and action_def.verifier:
        try:
            ok, vmsg = action_def.verifier(res, prop.params, ctx)
            res.verification_ok = ok
            res.verification_message = vmsg
            if not ok:
                res.success = False
                res.error = f"Verification mismatch: {vmsg}"
                res.failure_class = "verification_mismatch"
        except Exception as vexc:  # noqa: BLE001
            res.verification_ok = False
            res.success = False
            res.error = f"Verification error: {vexc}"
            res.failure_class = "verification_error"

    thread_id = _result_thread(s, prop)
    if res.success:
        s.transition_proposal_state(proposal_id, "done", audit_store=a_store)
        if thread_id:
            formatted_res = json.dumps(res.result) if isinstance(res.result, dict) else str(res.result)
            # A dispatched run posts its own run card (staff.run_link), so none is added here.
            _post_result(
                s,
                thread_id,
                body_md=f"**Action Executed**: `{prop.action}`\n\nResult: {formatted_res}",
                meta={
                    "proposal_id": prop.id,
                    "action": prop.action,
                    "success": True,
                    "result": res.result,
                    "run_id": res.run_id,
                },
            )
    else:
        s.transition_proposal_state(
            proposal_id,
            "failed",
            reason=res.error or "Action failed",
            audit_store=a_store,
        )
        if thread_id:
            _post_result(
                s,
                thread_id,
                body_md=f"**Action Failed**: `{prop.action}`\n\nError: {res.error}\n\n*You can retry this action.*",
                meta={
                    "proposal_id": prop.id,
                    "action": prop.action,
                    "success": False,
                    "error": res.error,
                    "failure_class": res.failure_class,
                    "can_retry": True,
                },
            )

    return res


# ─── Register Standard Catalogue ─────────────────────────────────────────────

register_standard_actions(ACTION_REGISTRY)
register_maintenance_actions(ACTION_REGISTRY)
register_work_request_actions(ACTION_REGISTRY)
