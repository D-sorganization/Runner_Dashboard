"""Run-bound mint policy for hub fleet run credentials (RM#2855 / F-01, F-02)."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import HTTPException
from identity import Principal, identity_manager, principal_has_scope
from machine_registry import canonical_node_token, load_machine_registry, machines_claiming_node_token
from staff.adapters import ADAPTERS
from staff.dispatch_self_claim import expected_staff_session
from staff.fleet_run_token_service import assert_repositories_allowed_for_role
from staff.store import ACTIVE_STATUSES, RunRecord
from staff.tokens import is_active_run_principal

from staff.roles import RoleSpec, load_roles

log = logging.getLogger("dashboard.staff.fleet_run_mint")

FLEET_RUN_CREDENTIAL_MINT_SCOPE = "fleet.run_credential.mint"


def principal_mint_scope_denied(principal: Principal) -> bool:
    """True when this principal must never receive a run JWT (admin / wildcard)."""
    if "admin" in principal.roles:
        return True
    return principal_has_scope(principal, "*")


def load_active_run_for_mint(run_id: str) -> RunRecord:
    """Resolve an active staff run for credential minting (fail closed, opaque 403)."""
    from staff.runner import get_runner  # noqa: PLC0415

    rid = str(run_id or "").strip()
    if not rid:
        raise HTTPException(status_code=403, detail="run not found or not authorized")
    rec = get_runner().store.get_run(rid)
    if rec is None or rec.status not in ACTIVE_STATUSES:
        raise HTTPException(status_code=403, detail="run not found or not authorized")
    return rec


def lease_principal_id_for_run(rec: RunRecord) -> str:
    """RM lease agent id for the run's provider (``agent-<lease_agent>``)."""
    adapter = ADAPTERS.get(rec.provider)
    if adapter is None:
        raise HTTPException(status_code=500, detail=f"unknown provider {rec.provider!r}")
    return f"agent-{adapter.lease_agent}"


def role_spec_for_run(rec: RunRecord) -> RoleSpec:
    role = load_roles().get(rec.role)
    if role is None:
        raise HTTPException(status_code=500, detail=f"unknown staff role {rec.role!r}")
    if not role.repos:
        raise HTTPException(status_code=403, detail="role has no repository scope")
    return role


def repositories_for_run_mint(role: RoleSpec, repo: str) -> list[str]:
    """Primary repository slug list derived from the run record (fail closed when empty).

    Post: the single returned repository is inside ``role.repos`` (403 otherwise).
    """
    raw = str(repo or "").strip()
    if not raw:
        raise HTTPException(status_code=403, detail="run has no repository scope")
    assert_repositories_allowed_for_role(role, [raw])
    return [raw]


def assert_run_lease_bound(rec: RunRecord) -> None:
    """The run must hold its own RM lease session (``staff-<run_id>``); missing or foreign -> 403."""
    if not rec.lease_id or rec.lease_id != expected_staff_session(rec.id):
        raise HTTPException(status_code=403, detail="run not found or not authorized")


def assert_caller_node_bound_to_run(rec: RunRecord, caller_node: str) -> None:
    """The node presenting the request must be the machine that runs the run (RD#5158 follow-up).

    Hub-local runs are exempt: their credentials are minted in-process, never through
    the spoke endpoints. A missing or malformed node name, and any node that is not
    the run's machine (compared on registry canonical tokens, alias-resolved), is 403.
    """
    node = str(caller_node or "").strip()
    if not node:
        raise HTTPException(status_code=403, detail="run not found or not authorized")
    machine = str(rec.machine or "").strip()
    if not machine or machine.lower() == "local":
        return
    try:
        node_token = canonical_node_token(node)
        machine_token = canonical_node_token(machine)
    except ValueError:
        raise HTTPException(status_code=403, detail="run not found or not authorized") from None
    if node_token == machine_token:
        return
    registry = load_machine_registry()
    node_owners = set(machines_claiming_node_token(registry, node_token))
    machine_owners = set(machines_claiming_node_token(registry, machine_token))
    if not node_owners or node_owners != machine_owners:
        raise HTTPException(status_code=403, detail="run not found or not authorized")


def assert_lease_principal_mintable(lease_principal: str) -> None:
    """The credential subject must exist and never be admin / wildcard (fail closed, 403)."""
    target = identity_manager.get_principal(lease_principal)
    if target is None or principal_mint_scope_denied(target):
        raise HTTPException(status_code=403, detail="principal cannot receive run credentials")


@dataclass(frozen=True)
class RunMintGrant:
    """Server-derived mint subject; nothing here is caller-chosen."""

    run_id: str
    lease_principal: str
    role: RoleSpec
    repositories: list[str]


def authorize_run_mint(caller: Principal, run_id: str, *, caller_node: str) -> RunMintGrant:
    """Single policy gate for ``/api/fleet/run-token`` and ``/api/fleet/run-jwt`` (RM#2855 F-01/F-02).

    Pre: ``caller`` already holds ``fleet.run_credential.mint``.
    Post: the run is active and lease-bound, presented on the run's own machine,
    the caller is bound to it, the lease principal is mintable, and the repository
    is inside the role's repo list.
    Every denial is an HTTP 403 raised before any credential is minted.
    """
    rec = load_active_run_for_mint(run_id)
    assert_run_lease_bound(rec)
    assert_caller_node_bound_to_run(rec, caller_node)
    lease_principal = lease_principal_id_for_run(rec)
    assert_mint_caller_bound_to_run(caller, run_id=rec.id, role=rec.role, lease_principal=lease_principal)
    assert_lease_principal_mintable(lease_principal)
    role = role_spec_for_run(rec)
    repositories = repositories_for_run_mint(role, rec.repo)
    return RunMintGrant(run_id=rec.id, lease_principal=lease_principal, role=role, repositories=repositories)


def assert_mint_caller_bound_to_run(
    caller: Principal,
    *,
    run_id: str,
    role: str,
    lease_principal: str,
) -> None:
    """Caller must be fleet-peer, the run's ephemeral staff principal, or the lease agent."""
    if caller.id == "fleet-peer" or "fleet-peer" in caller.roles:
        return
    if is_active_run_principal(run_id=run_id, role=role, principal_id=caller.id):
        return
    if caller.id == lease_principal:
        return
    raise HTTPException(status_code=403, detail="caller is not authorized to mint for this run")


def audit_mint(*, kind: str, run_id: str, principal_id: str, caller_id: str) -> None:
    """Audit log for mint operations (ids only, never bearer secrets)."""
    log.info(
        "fleet run credential mint kind=%s run_id=%s principal=%s caller=%s",
        kind,
        run_id,
        principal_id,
        caller_id,
    )
