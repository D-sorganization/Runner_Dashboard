"""Repository_Management lease ritual, invoked as subprocesses (never imported).

check_agent_claim → atomic tokened issue lease (#5301) → post_agent_lease →
agent_communicate register, and the matching token-fenced release on exit.
Every step is best-effort and recorded as a run event; only a claim held by
someone else stops a run (``blocked``). The subprocess helper is shared with
the coordination API (``coordination.rm_scripts``); the durable lease reuses
the coordination CAS store, so a dispatch and a job-board claim on the same
issue contend for exactly one epoch in the typed ``issue`` key space.
"""

from __future__ import annotations

import math
import re
import time
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from activity_producers import record_job_claim_activity
from coordination import claim_state as claim_state_mod
from coordination import claims as claims_mod
from coordination.lease_expiry import is_expired, parse_expires
from coordination.rm_scripts import run_module
from staff.run_status import RunStatus, transition_to
from staff.store import RunRecord, RunStore
from staff.workspace import rm_root

from staff import dispatch_self_claim as dispatch_self_claim_mod

LEASE_SKIPPED_NOTE = (
    "Lease ritual could not run from this node; post a `lease:` comment on the issue yourself before editing."
)

_PATH_LIKE = re.compile(r"(?:[A-Za-z]:\\|/)[\w./\\-]{2,}")
_SECRET_LIKE = re.compile(r"(?:abs_|ghs_|ghp_|github_pat_|Bearer )\S+")


def _sanitize_reason(reason: object) -> str:
    """Redact path- and token-looking substrings from an RM-reported reason (#4156)."""
    text = str(reason or "").strip()
    if not text:
        return "unknown"
    text = _PATH_LIKE.sub("<redacted-path>", text)
    text = _SECRET_LIKE.sub("<redacted-token>", text)
    return text[:300]


def _claim_held(output: str) -> bool:
    compact = output.replace(" ", "").lower()
    return '"held":true' in compact or "held=true" in compact


def _issue_number(issue: object) -> int | None:
    """The positive int a lease key needs, or None (bools and non-numeric refs never key the CAS table, #5301)."""
    if isinstance(issue, bool):
        return None
    try:
        number = int(str(issue).lstrip("#"))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _blocks_on_claim_check(
    run_id: str, res_output: str, check: dict[str, Any] | None, *, agent: str, session: str
) -> bool:
    if check is not None:
        if not check.get("held"):
            return False
        if dispatch_self_claim_mod.is_own_dispatch_claim_hold(run_id, check, agent=agent, session=session):
            return False
        return True
    return _claim_held(res_output)


def acquire(store: RunStore, run_id: str, *, repo: str, issue: str, agent: str, branch: str) -> str | None:
    """Run the ritual. Returns the prompt note, or None when the run is blocked."""
    root = rm_root()
    if root is None:
        store.append_event(run_id, "lease", "Repository_Management checkout not found; lease ritual skipped")
        return LEASE_SKIPPED_NOTE
    session = dispatch_self_claim_mod.expected_staff_session(run_id)
    res = run_module("check_agent_claim", "--repo", repo, "--issue", issue, root=root)
    store.append_event(run_id, "lease", f"check_agent_claim rc={res.rc}: {res.output[:300]}")
    check = res.json()
    if _blocks_on_claim_check(run_id, res.output, check, agent=agent, session=session):
        transition_to(
            store,
            run_id,
            RunStatus.BLOCKED,
            failure_class="lease_blocked",
            ended_at=_now(),
            error="issue claim held by another agent",
        )
        _record_block_diagnostics(store, run_id, repo=repo, issue=issue, agent=agent, session=session, check=check)
        store.append_event(run_id, "blocked", "issue claim held by another agent; not starting")
        return None
    # Atomic tokened issue lease (#5301): the live read above is racy; the CAS epoch is what
    # makes "claimed by exactly one lane" hold when two dispatches pass the check together.
    issue_num = _issue_number(issue)
    if issue_num is None:
        store.append_event(run_id, "lease", f"atomic lease fencing skipped: non-numeric issue {issue!r}")
        cas_token: int | None = None
    else:
        # Do not replace an epoch while this process is releasing its remote mirror.
        with claims_mod.hold_issue(repo, issue_num):
            cas = claim_state_mod.acquire_compare_and_set(repo, issue_num, agent=agent, session=session, kind="issue")
        if not cas.acquired:
            transition_to(
                store,
                run_id,
                RunStatus.BLOCKED,
                failure_class="lease_blocked",
                ended_at=_now(),
                error="atomic issue lease held by another lane",
            )
            _record_block_diagnostics(
                store,
                run_id,
                repo=repo,
                issue=str(issue_num),
                agent=agent,
                session=session,
                check=claim_state_mod.holder_status_from_row(repo, issue_num, cas),
                storage_backend="claim_state.sqlite",
            )
            store.append_event(run_id, "blocked", "atomic issue lease held by another lane; not starting")
            return None
        cas_token = cas.token
    res = run_module(
        "post_agent_lease", "--repo", repo, "--issue", issue, "--agent", agent, "--session", session, root=root
    )
    store.append_event(run_id, "lease", f"post_agent_lease rc={res.rc}: {res.output[:300]}")
    lease_data = res.json()
    lease_payload = lease_data or {}
    if res.rc != 0 or not lease_payload.get("ok"):
        label_orphaned = lease_data is None or (
            bool(lease_payload.get("label_updated")) and not lease_payload.get("comment_posted")
        )
        if label_orphaned:
            if issue_num is not None:
                rollback_failure = claims_mod._rollback_failed_lease_write(repo, issue_num, agent, session)
                if rollback_failure is not None:
                    store.append_event(
                        run_id,
                        "lease",
                        f"orphan claim label rollback failed: {rollback_failure[:200]}",
                    )
        if issue_num is not None:
            # The run never started: drop only the epoch this acquire minted (#5301). A newer
            # lease that replaced it in the meantime stays held; the live mirror read above
            # remains the freshness authority for whatever comment may have landed anyway.
            claim_state_mod.get_store().abandon_acquire(
                repo, issue_num, agent=agent, session=session, kind="issue", token=cas_token
            )
        transition_to(
            store,
            run_id,
            RunStatus.BLOCKED,
            failure_class="lease_blocked",
            ended_at=_now(),
            error="post_agent_lease failed",
        )
        store.append_event(run_id, "blocked", "post_agent_lease failed; run not started")
        return None
    res = run_module(
        "agent_communicate",
        *("--repo", repo, "--session", session, "register"),
        *("--agent", agent, "--issue", issue, "--branch", branch),
        root=root,
    )
    store.append_event(run_id, "presence", f"register rc={res.rc}: {res.output[:300]}")
    store.update_run(run_id, lease_id=session, lease_token=cas_token)
    return (
        f"The issue lease and presence registration were posted for you (agent={agent}, session={session}); "
        "do not post them again."
    )


def tokened_issue_pre_launch_or_block(store: RunStore, plan: Any, rec: Any, *, agent: str) -> bool:
    """Re-verify a token-bound issue lease immediately before provider launch (#5507).

    ``acquire`` persists the CAS epoch on the run record before prompt/env
    preparation; this check closes the gap between that write and ``Popen``.
    Returns ``True`` when the run may launch: Cursor plans (their separate
    preflight renews or blocks), unbound runs with no recorded token, and
    tokened runs whose recorded epoch, holder (agent + session) and deadline
    still match the live ``claim_state`` row. On any loss — expired (the
    deadline instant itself is dead), replaced, malformed token/holder/
    deadline — the run is marked ``blocked`` and ``False`` is returned without
    touching the replacement's row; the token-fenced ``release`` in the
    worker's ``finally`` stays the only cleanup.
    """
    if getattr(plan, "provider", None) == "cursor-agent":
        return True
    latest = store.get_run(rec.id) if hasattr(store, "get_run") else None
    current = latest if latest is not None else rec
    token = getattr(current, "lease_token", None)
    if token is None:
        return True

    def _blocked(reason: str) -> bool:
        transition_to(
            store,
            rec.id,
            RunStatus.BLOCKED,
            failure_class="lease_blocked",
            ended_at=_now(),
            error=reason,
        )
        store.append_event(rec.id, "blocked", f"{reason}; not starting")
        return False

    try:
        expected = claim_state_mod.validate_lease_token(token)
    except ValueError:
        return _blocked("recorded issue lease token is malformed")
    session = getattr(current, "lease_id", None)
    if not isinstance(session, str) or not session.strip():
        return _blocked("recorded issue lease holder is missing")
    if not isinstance(agent, str) or not agent.strip():
        return _blocked("issue lease agent is missing")
    repo = getattr(plan, "repo", None)
    if not isinstance(repo, str) or not repo.strip():
        return _blocked("issue lease repository is missing")
    issue_num = _issue_number(getattr(plan, "issue_number", ""))
    if issue_num is None:
        return _blocked("tokened issue lease cannot be re-checked without an issue number")
    row = claim_state_mod.get_store().read(repo, issue_num, kind="issue")
    if row is None or (row.agent, row.session, row.token) != (agent, session, expected):
        return _blocked("issue lease lost or replaced before launch")
    try:
        deadline = parse_expires(row.expires_at)
    except ValueError:
        return _blocked("issue lease deadline is malformed")
    if deadline is not None and not math.isfinite(deadline):
        return _blocked("issue lease deadline is malformed")
    if is_expired(row.expires_at, now=time.time()):
        return _blocked("issue lease expired before launch")
    return True


def _record_block_diagnostics(
    store: RunStore,
    run_id: str,
    *,
    repo: str,
    issue: str,
    agent: str,
    session: str,
    check: dict[str, Any] | None,
    storage_backend: str = "rm.check_agent_claim",
) -> None:
    """Emit a ``job_board`` activity envelope so a later claim lookup has fenced evidence (#4156).

    The dispatch-admission block (here) and the operator claim lookup
    (``coordination.claims.check``) each take their own independent, uncached live
    GitHub read with no shared snapshot between them; by the time an operator looks,
    the holder may have legitimately released or the lease may have expired. Without
    a record of *this* read, a later "unheld" answer looks like an unexplained
    contradiction instead of two honest reads of a mutable source taken at different
    times. This reuses the same ``job_board`` activity stream ``coordination.claims``
    already writes "conflict" events to (DRY), rather than adding a second log.
    ``storage_backend`` names which store produced the blocking answer (#5301:
    ``claim_state.sqlite`` for a durable-lease conflict).
    """
    try:
        issue_num = int(issue)
    except (TypeError, ValueError):
        store.append_event(run_id, "lease", f"block diagnostics skipped: non-numeric issue {issue!r}")
        return
    data = check or {}
    held_agent = str(data.get("agent") or "")
    holder_principal = f"agent-{held_agent}" if held_agent else "unknown"
    try:
        record_job_claim_activity(
            kind="conflict",
            repo=repo,
            issue=issue_num,
            agent=agent,
            session=session,
            holder_principal=holder_principal,
            extra={
                "run_id": run_id,
                "decision": "lease_blocked",
                "held_reason": _sanitize_reason(data.get("reason")),
                "held_expires_at": data.get("expires_at") or "unknown",
                "observed_at": datetime.now(UTC).isoformat(),
                "storage_backend": storage_backend,
            },
        )
    except Exception as exc:  # noqa: BLE001 - diagnostics must never block the real block decision
        store.append_event(run_id, "lease", f"block diagnostics skipped: {exc}")


def release_reason(rec: RunRecord | None, *, crashed: bool = False) -> str:
    """Describe the recorded outcome; unknown or absent records never imply success."""
    if crashed:
        return "failed: crash"
    if rec is None:
        return "released: status unknown"
    if rec.failure_class == "timeout":
        minutes = "unknown"
        if rec.started_at and rec.ended_at:
            try:
                elapsed = datetime.fromisoformat(rec.ended_at) - datetime.fromisoformat(rec.started_at)
                minutes = f"{max(0.0, elapsed.total_seconds()) / 60:g}"
            except (ValueError, TypeError):
                pass  # Malformed timestamps must not prevent lease cleanup.
        return f"timeout: {minutes} min"
    if rec.status == "succeeded":
        if rec.pr_number:
            outcome = " ".join(rec.outcome.split()) or f"PR #{rec.pr_number} opened"
            return f"completed: {outcome}"
        return "no-op: run finished without a PR"
    if rec.status == "failed":
        return f"failed: {' '.join(rec.failure_class.split()) or 'error'}"
    if rec.status == "cancelled":
        return "cancelled"
    if rec.status == "needs_input":
        return "skipped: needs input"
    return f"released: status {' '.join(rec.status.split()) or 'unknown'}"


def release(store: RunStore, run_id: str, *, repo: str, issue: str, agent: str, reason: str) -> None:
    """Release with an explicit, single-line reason before invoking RM.

    Post: the durable ``issue``-key lease row this run minted is released by its token
    (#5301) — never a replacement's — and an unbound legacy row falls back to identity.
    """
    if not isinstance(reason, str) or not reason.strip() or "\r" in reason or "\n" in reason:
        raise ValueError("reason must be a non-empty single-line string")
    root = rm_root()
    current = store.get_run(run_id)
    if root is None or current is None or not current.lease_id:
        return
    token = current.lease_token
    session = current.lease_id
    issue_num = _issue_number(issue)

    def still_owned() -> bool:
        if token is None:
            return True  # Pre-binding runs release by identity.
        if issue_num is None:
            store.append_event(run_id, "lease", "tokened release skipped: missing issue key")
            return False
        try:
            claims_mod.require_lease_token(repo, issue_num, agent=agent, session=session, token=token)
        except claims_mod.StaleLeaseTokenError:
            store.append_event(run_id, "lease", "release skipped: stale issue lease")
            return False
        return True

    with claims_mod.hold_issue(repo, issue_num) if issue_num is not None else nullcontext():
        if not still_owned():
            return
        run_module("agent_communicate", "--repo", repo, "--session", session, "release", root=root)
        # A different worker may have replaced the epoch during the presence call.
        if not still_owned():
            return
        run_module(
            "release_agent_lease",
            "--repo",
            repo,
            "--issue",
            issue,
            "--agent",
            agent,
            "--session",
            session,
            "--reason",
            reason,
            root=root,
        )
        if issue_num is not None:
            released = claim_state_mod.get_store().release(
                repo, issue_num, agent=agent, session=session, kind="issue", token=token
            )
            store.append_event(
                run_id,
                "lease",
                f"atomic lease row released={released}" + ("" if token is not None else " (unbound legacy run)"),
            )
        store.append_event(run_id, "lease", "lease and presence released")


def _now() -> str:
    from staff.store import _now as store_now  # noqa: PLC0415

    return store_now()
