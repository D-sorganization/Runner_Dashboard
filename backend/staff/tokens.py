"""Scoped per-run credentials for staff runs (issue #1310, SC-E2).

Mints short-lived, fine-grained Bearer tokens for staff runs so roles can invoke
allowed fleet actions against dashboard routes. Token scopes are the intersection
of the role's declared ``fleet_actions`` (SC-E1) and the dashboard's ``ACTION_POLICY``.
Tokens expire at run deadline (TTL) and are revoked upon run termination or orphan
reconciliation. Tokens never bypass approval gates.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import time
from collections.abc import Iterable
from typing import Any, Final

from identity import SCOPE_PRESETS, Principal, identity_manager
from staff.run_token_scopes import extra_run_scopes_for_role

log = logging.getLogger("dashboard.staff.tokens")

# Fixed catalog of fleet actions and the scopes they require (Runner_Dashboard SC-E2 / RM#1734 SC-E1)
FLEET_ACTION_SCOPES: Final[dict[str, tuple[str, ...]]] = {
    "runner.start": ("runners.control", "fleet.maintain"),
    "runner.stop": ("runners.control", "fleet.maintain"),
    "runner.restart": ("runners.control", "fleet.maintain"),
    "runner.scale": ("runners.scale",),
    "fleet.node_up": ("fleet.control", "fleet.maintain"),
    "fleet.node_down": ("fleet.control", "fleet.maintain"),
    "queue.purge_stale": ("workflows.control", "fleet.maintain"),
    "run.cancel": ("workflows.control", "fleet.maintain"),
    "run.rerun": ("workflows.control", "fleet.maintain"),
    "queue.diagnose": ("runners.control", "fleet.maintain"),
    "host.vhdx_compact": ("system.control", "fleet.maintain"),
    "dashboard.restart": ("system.control", "fleet.maintain"),
}

ACTION_POLICY: Final[frozenset[str]] = frozenset(FLEET_ACTION_SCOPES.keys())

_active_run_tokens: dict[str, str] = {}  # run_id -> principal_id


def active_run_id_for_principal(principal_id: str) -> str | None:
    """Resolve only an exact principal ID currently bound in the run-token registry."""
    return next(
        (
            run_id
            for run_id, active_principal_id in tuple(_active_run_tokens.items())
            if active_principal_id == principal_id
        ),
        None,
    )


def is_active_run_principal(*, run_id: str, role: str, principal_id: str) -> bool:
    """Match an already authenticated caller to its exact active run binding.

    Authentication must verify the token and its TTL before this ownership check.
    A staff-shaped ID alone never establishes a run binding or grants any scope.
    """
    return bool(role) and principal_id == f"staff:{role}:{run_id}" and _active_run_tokens.get(run_id) == principal_id


def resolve_run_scopes(fleet_actions: Iterable[str]) -> list[str]:
    """Calculate granted API scopes as the intersection of role actions and ACTION_POLICY."""
    granted_actions = set(fleet_actions) & ACTION_POLICY
    scopes: set[str] = set()
    for action in granted_actions:
        scopes.update(FLEET_ACTION_SCOPES[action])
    return sorted(scopes)


def mint_run_token(
    role: str,
    run_id: str,
    fleet_actions: Iterable[str],
    ttl_seconds: float,
    library_read: bool = False,
) -> str:
    """Mint a short-lived token for a staff run.

    Principal ID: ``staff:<role>:<run_id>``
    Scopes: intersection of role fleet_actions and ACTION_POLICY, plus
    ``library.read`` iff the role spec's ``library_read`` is explicitly True (#2623)
    TTL: run deadline in seconds
    """
    if not role or not run_id:
        raise ValueError("role and run_id are required to mint a staff run token")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")

    scope_set = (
        set(resolve_run_scopes(fleet_actions))
        | set(extra_run_scopes_for_role(role))
        | {"staff.github_credential", "staff.relay.write", "coordination.related.read"}
    )
    if library_read is True:
        scope_set.add("library.read")
    scopes = sorted(scope_set)
    principal_id = f"staff:{role}:{run_id}"
    role_preset = f"staff-run:{run_id}"

    principal = Principal(
        id=principal_id,
        type="bot",
        name=f"Staff run {run_id} ({role})",
        roles=[role_preset],
        scopes=scopes,
    )

    SCOPE_PRESETS[role_preset] = list(scopes)

    raw_token = f"run_{secrets.token_urlsafe(32)}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    expires_at = time.time() + ttl_seconds

    identity_manager.add_ephemeral_token(
        token_hash=token_hash,
        principal=principal,
        expires_at=expires_at,
        name=f"staff-run-{run_id}",
    )
    _active_run_tokens[run_id] = principal_id

    log.info(
        "Minted staff run token for %s (principal=%s, scopes=%s, ttl=%.1fs)",
        run_id,
        principal_id,
        scopes,
        ttl_seconds,
    )
    return raw_token


def revoke_run_token(run_id: str) -> bool:
    """Revoke any active ephemeral tokens and credentials for run_id."""
    principal_id = _active_run_tokens.pop(run_id, None) or f"staff:*:{run_id}"
    role_preset = f"staff-run:{run_id}"
    SCOPE_PRESETS.pop(role_preset, None)

    identity_manager.revoke_ephemeral_principal(principal_id)
    # Also clean up any matching by prefix/suffix if principal_id had wildcard or exact match
    to_remove = [
        pid
        for pid in list(identity_manager._ephemeral_principals.keys())
        if pid.endswith(f":{run_id}") or pid == principal_id
    ]
    for pid in to_remove:
        identity_manager.revoke_ephemeral_principal(pid)

    log.debug("Revoked staff run token for %s", run_id)
    return True


def authorization_headers_for_relay_delivery(
    run_id: str,
    *,
    role_hint: str | None = None,
) -> dict[str, str]:
    """Mint relay-card bearer headers for a run id (store row or trusted outbox role hint)."""
    from staff.store import RunRecord, get_store

    rec = get_store().get_run(run_id)
    if rec is not None:
        return authorization_headers_for_run(rec)
    role = (role_hint or "").strip()
    if not role:
        raise ValueError(f"run {run_id!r} not in store and no role hint for relay auth")
    # Outbox payloads carry the Barb role; use only when the local store row is missing (tests).
    stub = RunRecord(
        id=run_id,
        role=role,
        provider="",
        model=None,
        machine="",
        repo="",
        target_kind="",
        target_ref="",
        prompt="",
    )
    return authorization_headers_for_run(stub)


def authorization_headers_for_run(
    run: Any,
    *,
    ttl_seconds: float | None = None,
    fleet_actions: Iterable[str] | None = None,
) -> dict[str, str]:
    """Bearer headers for an active staff run to authorize relay-card writes."""
    from staff.store import RunRecord

    from staff.roles import load_roles

    if not isinstance(run, RunRecord):
        raise TypeError("run must be a RunRecord")
    library_read = False
    actions: Iterable[str]
    if fleet_actions is not None:
        actions = fleet_actions
    else:
        role_spec = load_roles().get(run.role)
        if role_spec is None:
            actions = ()
        else:
            actions = role_spec.fleet_actions
            library_read = role_spec.library_read
    ttl = 86400.0 if ttl_seconds is None else ttl_seconds
    token = mint_run_token(
        run.role,
        run.id,
        actions,
        ttl_seconds=ttl,
        library_read=library_read,
    )
    return {
        "Authorization": f"Bearer {token}",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json",
    }
