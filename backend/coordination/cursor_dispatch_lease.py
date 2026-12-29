"""Pre-launch/pre-publish path-lease re-check hook for Cursor dispatch (#3931 S2, #5278).

``claim_state.issue_claims`` is the single authoritative lease table for
``(repo, kind, number)`` (#5278): Cursor cloud dispatch reserves its issue or
PR target there first so it contends on the same monotonic epoch and append-only
claim log as operator claims, job-board claims, and staff dispatch leases.
``path_lease_store`` (S1) stays as a strict mirror that can refuse a launch
when held by an external path-lease caller, and can never grant a lease alone.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from typing import Any

from coordination import claim_state as claim_state_mod
from coordination.lease_expiry import is_expired
from coordination.models import bare_repo
from path_lease_store import LeaseConflictError, PathLeaseRecord, PathLeaseStore, default_path_lease_db_path

CURSOR_LEASE_AGENT = "cursor-agent"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ClaimBinding:
    bare_repo: str
    kind: str
    number: int
    session: str
    token: int
    owned_by_hook: bool

    def is_current(
        self,
        claims: claim_state_mod.ClaimStateStore,
        *,
        mirror_deadline: float | None = None,
        confirm_expiry: bool = False,
    ) -> bool:
        """Check the launch token and all known deadlines after the last read."""
        started = time.time() if confirm_expiry else None
        try:
            row = claims.read(self.bare_repo, self.number, kind=self.kind)
        except claim_state_mod.MalformedClaimEpochError:
            return False  # A malformed held epoch can never prove this binding (#5561).
        now = time.time()
        # During finalization a concurrent renewal can keep the token alive
        # beyond the observed deadline. Confirm once if it passed during the read.
        if started is not None and row is not None and row.expires_at is not None and started < row.expires_at <= now:
            try:
                row = claims.read(self.bare_repo, self.number, kind=self.kind)
            except claim_state_mod.MalformedClaimEpochError:
                return False
            now = time.time()
        return (
            row is not None
            and (row.agent, row.session, row.token) == (CURSOR_LEASE_AGENT, self.session, self.token)
            and not is_expired(row.expires_at, now=now)
            and not is_expired(mirror_deadline, now=now)
        )


_registry_lock = threading.Lock()
_active_leases: dict[str, PathLeaseRecord] = {}
_claim_bindings: dict[str, _ClaimBinding] = {}


def _require_non_blank(field: str, value: object) -> str:
    """Contract: identity and repository fields are non-blank ``str`` values, never coerced."""
    if isinstance(value, bool) or not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-blank string, got {value!r}")
    return value.strip()


def _require_positive_ttl(ttl_seconds: object) -> float:
    """Contract: TTL is a finite number strictly greater than zero."""
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
        raise ValueError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")
    ttl = float(ttl_seconds)
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")
    return ttl


def _target_key(repo: str, issue_number: int | None, pr_number: int | None) -> tuple[str, str, int, str]:
    """Resolve ``(bare_repo, kind, number, scope)`` for one Cursor dispatch target.

    Pre: ``repo`` is a non-blank repository name (bare or ``owner/name``) and
    at least one of ``issue_number`` / ``pr_number`` is a positive int.
    Post: ``bare`` has any ``owner/`` prefix stripped via :func:`bare_repo`,
    ``kind`` is ``"issue"`` or ``"pr"``, ``number > 0``, and ``scope`` is
    ``f"{kind}:{number}"``.
    """
    clean_repo = _require_non_blank("repo", repo)
    bare = bare_repo(clean_repo).strip()
    if not bare:
        raise ValueError(f"repo must name a repository, got {repo!r}")
    scope = cursor_dispatch_scope(issue_number, pr_number)
    kind, raw_num = scope.split(":", 1)
    number = int(raw_num)
    if number <= 0:
        raise ValueError(f"{kind} number must be positive, got {number!r}")
    return bare, kind, number, scope


def has_dispatch_scope(issue_number: int | None, pr_number: int | None) -> bool:
    """Whether a Cursor dispatch target carries the issue/PR scope its lease requires."""
    return bool(issue_number or pr_number)


def cursor_dispatch_scope(issue_number: int | None, pr_number: int | None) -> str:
    """The lease scope key for a Cursor dispatch target: ``issue:<n>`` or ``pr:<n>``."""
    if not has_dispatch_scope(issue_number, pr_number):
        raise ValueError("Cursor dispatch requires an issue or PR number for its lease scope")
    if issue_number:
        return f"issue:{issue_number}"
    return f"pr:{pr_number}"


def pre_launch_lease_recheck(
    repo: str,
    issue_number: int | None,
    pr_number: int | None,
    owner: str,
    ttl_seconds: float,
    *,
    claim_session: str | None = None,
    owned_by_hook: bool = True,
    expected_token: int | None = None,
) -> PathLeaseRecord | None:
    """Atomically reserve the target on the shared ``claim_state`` table and mirror to ``PathLeaseStore``.

    Pre: ``repo`` and ``owner`` (and ``claim_session`` if given) are non-blank
    strings, ``ttl_seconds`` is finite and > 0, and either ``issue_number`` or
    ``pr_number`` is a positive int.
    If supplied, expected_token must identify this session's open epoch.
    Post: returns the mirror :class:`PathLeaseRecord` iff both ``claim_state``
    and ``PathLeaseStore`` admit this holder; returns ``None`` on any conflict
    without leaving a freshly-minted ``claim_state`` epoch leaked behind.
    """
    bare, kind, number, scope = _target_key(repo, issue_number, pr_number)
    clean_owner = _require_non_blank("owner", owner)
    ttl = _require_positive_ttl(ttl_seconds)
    session = _require_non_blank("claim_session", claim_session) if claim_session is not None else clean_owner

    claim_store = claim_state_mod.get_store()
    cas = claim_store.try_acquire(
        bare,
        number,
        agent=CURSOR_LEASE_AGENT,
        session=session,
        kind=kind,
        reserve_ttl_s=ttl,
        expected_token=expected_token,
    )
    if not cas.acquired:
        return None

    with ExitStack() as rollback:
        if not cas.renewed:
            rollback.callback(
                claim_store.abandon_acquire,
                bare,
                number,
                agent=CURSOR_LEASE_AGENT,
                session=session,
                kind=kind,
                token=cas.token,
            )
        with closing(PathLeaseStore(default_path_lease_db_path())) as mirror:
            try:
                # A new claim generation must never inherit a previous launch's release handle.
                record = mirror.acquire(repo, scope, clean_owner, ttl, run_id=f"claim:{cas.token}")
                with _registry_lock:
                    if record.lease_id not in _claim_bindings:
                        rollback.callback(_release_mirror_quietly, record)
                live = mirror.check(repo, scope)
            except LeaseConflictError:
                return None

        # Opening or writing the mirror can block beyond the original reservation.
        # Read the authority last, without renewing a lost epoch.
        binding = _ClaimBinding(bare, kind, number, session, cas.token, owned_by_hook or not cas.renewed)
        if live is None or live.lease_id != record.lease_id:
            return None
        if not binding.is_current(claim_store, mirror_deadline=live.expires_at):
            return None

        with _registry_lock:
            existing = _claim_bindings.get(record.lease_id)
            # The ritual releases its own renewal. Any fresh epoch belongs to this hook.
            if existing is not None and existing.owned_by_hook:
                binding = replace(binding, owned_by_hook=True)
            _claim_bindings[record.lease_id] = binding
        rollback.pop_all()
        return record


def pre_publish_lease_recheck(
    repo: str,
    issue_number: int | None,
    pr_number: int | None,
    owner: str,
    *,
    claim_session: str | None = None,
) -> bool:
    """``True`` iff neither ``claim_state`` nor ``PathLeaseStore`` is held by another live owner.

    Pre: ``repo`` and ``owner`` (and ``claim_session`` if given) are non-blank
    strings and either ``issue_number`` or ``pr_number`` is a positive int.
    Post: returns ``False`` whenever another lane/run holds a live epoch in the
    shared ``claim_state`` table or a live mirror row in ``PathLeaseStore``.
    """
    bare, kind, number, scope = _target_key(repo, issue_number, pr_number)
    clean_owner = _require_non_blank("owner", owner)
    session = _require_non_blank("claim_session", claim_session) if claim_session is not None else clean_owner

    try:
        row = claim_state_mod.get_store().read(bare, number, kind=kind)
    except claim_state_mod.MalformedClaimEpochError:
        return False  # Held but unreadable: publish admission stays closed (#5561).
    if row is not None and (row.expires_at is None or not is_expired(row.expires_at, now=time.time())):
        if (row.agent, row.session) != (CURSOR_LEASE_AGENT, session):
            return False

    store = PathLeaseStore(default_path_lease_db_path())
    try:
        rec = store.check(repo, scope)
    except LeaseConflictError:
        return False
    finally:
        store.close()
    return rec is None or rec.owner == clean_owner


def _release_mirror_quietly(lease: PathLeaseRecord) -> bool:
    """Return whether the mirror explicitly refused this generation during cleanup."""
    try:
        with closing(PathLeaseStore(default_path_lease_db_path())) as store:
            store.release(lease.lease_id, lease.owner)
    except LeaseConflictError:
        return True
    except Exception:  # noqa: BLE001 - runs in the runner's cleanup path
        log.exception("cursor lease %s: path-lease mirror release failed", lease.lease_id)
    return False


def release_lease_quietly(lease: PathLeaseRecord) -> bool:
    """Release both owned generations, reporting a confirmed conflict even if the other store fails."""
    with _registry_lock:
        binding = _claim_bindings.pop(lease.lease_id, None)

    # Each store is freed on its own: a failure in one is logged and its row expires by TTL.
    conflict = _release_mirror_quietly(lease)
    if binding is None or not binding.owned_by_hook:
        return conflict
    try:
        released = claim_state_mod.get_store().release(
            binding.bare_repo,
            binding.number,
            agent=CURSOR_LEASE_AGENT,
            session=binding.session,
            kind=binding.kind,
            token=binding.token,
        )
        return conflict or not released
    except Exception:  # noqa: BLE001 - runs in the runner's cleanup path
        log.exception("cursor lease %s: claim_state release failed", lease.lease_id)
        return conflict


def _reserve_launch_lease(plan: Any, rec: Any, wall_clock_timeout: float) -> PathLeaseRecord | None:
    """Bind admission to the staff epoch recorded after the initial run snapshot."""
    from staff.cloud_dispatch import targets_from_record
    from staff.dispatch_self_claim import expected_staff_session

    issue_number, pr_number = targets_from_record(plan.target_kind, plan.target_ref)
    ritual_session = expected_staff_session(rec.id)
    ritual_holds_claim = False
    expected_token = None
    if plan.lease_ritual and issue_number:
        expected_token = rec.lease_token
        lease_id = rec.lease_id
        if expected_token is not None and lease_id != ritual_session:
            return None
        if lease_id or expected_token is not None:
            ritual_holds_claim = True
        else:
            bare, kind, number, _ = _target_key(plan.repo, issue_number, None)
            try:
                row = claim_state_mod.get_store().read(bare, number, kind=kind)
            except claim_state_mod.MalformedClaimEpochError:
                return None  # Cannot prove the ritual epoch; block launch (#5561).
            if (
                row is not None
                and (row.expires_at is None or not is_expired(row.expires_at, now=time.time()))
                and (row.agent, row.session) == (CURSOR_LEASE_AGENT, ritual_session)
            ):
                ritual_holds_claim = True
                expected_token = row.token
    claim_session = ritual_session if ritual_holds_claim else rec.id
    return pre_launch_lease_recheck(
        plan.repo,
        issue_number,
        pr_number,
        rec.id,
        wall_clock_timeout + 300.0,
        claim_session=claim_session,
        owned_by_hook=not ritual_holds_claim,
        expected_token=expected_token,
    )


def cursor_pre_launch_or_block(run_store: Any, plan: Any, rec: Any, wall_clock_timeout: float) -> bool:
    """Runner hook: re-check the lease right before launch; mark the run blocked on conflict.

    No-ops (returns ``True``) for non-``cursor-agent`` plans. When ``plan.lease_ritual``
    already reserved the issue in ``claim_state`` under ``expected_staff_session(rec.id)``,
    this hook renews that same epoch without self-blocking and leaves final release to
    the ritual's ``finally`` path.
    """
    if plan.provider != CURSOR_LEASE_AGENT:
        return True
    from staff.store import _now

    # The original snapshot predates staff acquisition. Never infer a skipped
    # ritual from a run that has disappeared while launch was being prepared.
    if plan.lease_ritual:
        rec = run_store.get_run(rec.id)
        if rec is None:
            return False
    try:
        lease = _reserve_launch_lease(plan, rec, wall_clock_timeout)
    except claim_state_mod.InvalidLeaseTokenError:
        lease = None
    if lease is None:
        from staff.run_status import RunStatus, transition_to

        transition_to(
            run_store,
            rec.id,
            RunStatus.BLOCKED,
            failure_class="cursor_path_lease_blocked",
            ended_at=_now(),
            error="cursor dispatch lease unavailable or staff binding no longer current",
        )
        run_store.append_event(
            rec.id, "blocked", "pre-launch path-lease re-check: scope unavailable or staff binding lost"
        )
        return False
    with _registry_lock:
        _active_leases[rec.id] = lease
    return True


def _check_launch_mirror(lease: PathLeaseRecord) -> tuple[bool, float | None]:
    """Return confirmed loss and the observed deadline. A failed read proves neither."""
    try:
        with closing(PathLeaseStore(default_path_lease_db_path())) as mirror:
            live = mirror.check(lease.repo, lease.scope)
            # check() can expire a fetched row after another connection renewed it.
            # Confirm absence once. A different lease ID still proves replacement.
            if live is None:
                live = mirror.check(lease.repo, lease.scope)
            if live is None or live.lease_id != lease.lease_id:
                return True, None
            return False, live.expires_at
    except LeaseConflictError:
        return True, None
    except Exception:  # noqa: BLE001 - cleanup must continue
        log.exception("cursor lease %s: pre-publish mirror check failed", lease.lease_id)
        return False, None


def cursor_finalize_on_publish(run_store: Any, rec_id: str) -> None:
    """Runner hook: re-check + release a registered Cursor lease; never raises.

    The runner calls this first in its ``finally`` block, so an error here must not skip
    the run-token revocation and worktree cleanup that follow.
    """
    with _registry_lock:
        lease = _active_leases.pop(rec_id, None)
        if lease is None:
            return
        binding = _claim_bindings.get(lease.lease_id)
    lost, mirror_deadline = _check_launch_mirror(lease)
    lost = lost or binding is None

    # The staff ritual releases its own claim. Check it even if the mirror was unavailable.
    if binding is not None and not lost:
        try:
            lost = not binding.is_current(claim_state_mod.get_store(), confirm_expiry=True)
        except Exception:  # noqa: BLE001 - both releases must still run
            log.exception("cursor lease %s: pre-publish claim check failed", lease.lease_id)

    # The claim read can outlast a mirror deadline, even when it raises. A renewal
    # keeps the lease ID, so confirm expiry instead of trusting the old deadline.
    if not lost and is_expired(mirror_deadline, now=time.time()):
        lost, _ = _check_launch_mirror(lease)

    # A successor can take over after the last read. Always attempt both releases.
    conflict = release_lease_quietly(lease)
    if lost or conflict:
        try:
            run_store.append_event(rec_id, "lease", "pre-publish path-lease re-check: launch lease lost or replaced")
        except Exception:  # noqa: BLE001 - event storage must not block subsequent runner cleanup
            log.exception("cursor lease %s: could not record lease loss", lease.lease_id)
