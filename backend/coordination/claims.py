"""Issue claims (leases) via the serving hub and the RM mirror (issues #1229, #1244, #4270).

``claim_state`` SQLite compare-and-set is the authoritative hold. RM
``post_agent_lease`` / ``release_agent_lease`` / ``check_agent_claim`` are the
GitHub mirror. A failed mirror leaves the SQLite row held.

RM shapes this module relies on (``shared_scripts/agent_coordination.py``):

* ``check_agent_claim`` always exits 0 and fails open: ``{held: false,
  reason: "error:<Exc>"}`` means GitHub could not be read, not "free".
  ``held: true`` may carry no ``agent`` (``do-not-automate`` label, open PR,
  referencing branch) and never carries the lease's ``session`` today.
* ``post_agent_lease`` / ``release_agent_lease`` print a ``LeaseWriteResult``:
  ``{label_updated, comment_posted, receipt, errors: [...], ok}``. The lease
  comment is the GitHub mirror, so a posted comment with a failed label is a
  partial success (200 + ``warnings``), not a failure.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from activity_producers import record_job_claim_activity
from coordination import board as board_mod
from coordination import claim_state as claim_state_mod
from coordination import gh_cli
from coordination.board import BOARD_COMMENT_LIMIT, RMScriptError
from coordination.board_pagination import BoardConfigUnavailable, board_config
from coordination.gh_cli import gh_api_json
from coordination.issue_bounds import MAX_SQLITE_INTEGER
from coordination.lease_expiry import is_expired
from coordination.pr_age_rule import claim_blocked_by_aging_prs
from coordination.rm_scripts import ScriptResult, run_module
from staff.claim_guard import closing_pr_for, full_repo
from staff.workspace import rm_root

log = logging.getLogger("dashboard.coordination.claims")
FAIL_OPEN_PREFIX = "error:"
_BRANCH_FOR_ISSUE = re.compile(r"(?:^|/)(\d+)(?:-|$)")

_locks_guard = threading.Lock()
_issue_locks: dict[str, threading.RLock] = {}


EvidenceFetch = Callable[[str], Any]
# Tests monkeypatch this seam so a unit test never touches live GitHub.
evidence_fetch: EvidenceFetch = gh_api_json


def _landed_pr(repo_full: str, issue: int) -> dict[str, Any] | None:
    """An open or merged PR (among the 100 most recently updated) whose title/body closes ``issue``."""
    # One recency-sorted page, not ``--paginate``: walking a repo's whole PR history blew the
    # lease-release hook's 20s budget (#4546). The closing PR was just pushed, so it is recent.
    pulls = evidence_fetch(f"/repos/{repo_full}/pulls?state=all&sort=updated&direction=desc&per_page=100")
    candidates = [
        pr for pr in (pulls if isinstance(pulls, list) else []) if pr.get("state") != "closed" or pr.get("merged_at")
    ]
    return closing_pr_for(candidates, issue)


def _pushed_branch(repo_full: str, issue: int) -> str | None:
    """Remote branch whose last path segment is ``<issue>-...`` (the fleet's lane-branch convention)."""
    branches = gh_cli.gh_api_json_all(f"/repos/{repo_full}/branches")
    for entry in branches if isinstance(branches, list) else []:
        name = str(entry.get("name") or "") if isinstance(entry, dict) else ""
        match = _BRANCH_FOR_ISSUE.search(name)
        if match and int(match.group(1)) == issue:
            return name
    return None


def classify_release_reason(repo: str, issue: int, *, agent_reason: str) -> str:
    """The real release outcome from evidence (#3274), never the agent's say-so.

    A lease release is classified from an open/merged PR or a pushed branch referencing
    ``issue``, not from ``agent_reason`` (which defaults to the misleading "work completed"
    at the request layer even when nothing landed). No evidence, or evidence unreadable,
    both fail closed to ``abandoned`` — never ``completed``. Reuses ``staff.claim_guard``'s
    PR/branch lookups (the same evidence #3035's release-outcome work relies on) rather than
    adding a second classifier.
    """
    repo_full = full_repo(repo)
    try:
        pr = _landed_pr(repo_full, issue)
        if pr is not None:
            pr_ref = f"PR #{pr.get('number')} {pr.get('html_url') or ''}".strip()
            if pr.get("merged_at"):
                return f"completed: {pr_ref}"
            return f"pr_open: {pr_ref}"
        branch = _pushed_branch(repo_full, issue)
        if branch is not None:
            return f"branch_pushed: branch {branch} pushed"
    except Exception as exc:  # noqa: BLE001
        return f"abandoned: evidence lookup unavailable ({exc}); agent reported: {agent_reason}"
    return f"abandoned: no PR or branch found for #{issue}; agent reported: {agent_reason}"


class AgingPrBlockedError(RuntimeError):
    """Agent owns a PR older than the fleet rule; the API maps this to 409."""

    def __init__(self, detail: dict[str, Any]) -> None:
        super().__init__(detail.get("message") or "aging PR blocks claim")
        self.detail = detail

    def to_detail(self) -> dict[str, Any]:
        return {
            **self.detail,
            "guidance": "Diagnose CI, iterate, or close the aging PR before claiming new work.",
        }


class ClaimHeldError(RuntimeError):
    """The issue is held by someone other than this agent+session; the API maps this to 409."""

    def __init__(self, status: dict[str, Any]) -> None:
        super().__init__(f"claim held by {status.get('agent') or 'another holder'}")
        self.status = status

    def to_detail(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "held_by": self.status.get("agent") or "",
            "reason": self.status.get("reason") or "",
            "expires_at": self.status.get("expires_at"),
            "guidance": "Pick another issue, or message the holder via POST /api/coordination/messages. "
            "Only the same agent and session may renew a lease.",
        }


class StaleLeaseTokenError(RuntimeError):
    """The lease is no longer current. The API maps this to 409."""

    def to_detail(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "reason": "stale lease token",
            "guidance": "Do not use this token. Check the current holder and deadline before claiming again.",
        }


class MissingLeaseTokenError(RuntimeError):
    """A release names no lease epoch and the caller is not the hub; the API maps this to 422 (#5278)."""

    def to_detail(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "reason": "lease token required",
            "guidance": "Send the lease_token returned by your claim; a stale one is a 409. There is no "
            "agent+session fallback — only the hub closes an epoch without a token (#5278).",
        }


def require_lease_token(
    repo: str, issue: int, *, agent: str, session: str, token: int, kind: str = "issue"
) -> claim_state_mod.ClaimRow:
    """Return the matching epoch or raise. Launch checks its deadline too, while release may close an expired row."""
    # A positive integer beyond the storage range cannot match any minted epoch.
    # Refuse it as stale (409) before attempting to validate a SQLite binding.
    if isinstance(token, int) and token > MAX_SQLITE_INTEGER:
        raise StaleLeaseTokenError(f"lease token exceeds the epoch range for {repo}#{kind}#{issue}")
    # Contract first: a bool/float/str token must never ``==`` the epoch (#5301).
    expected = claim_state_mod.validate_lease_token(token)
    row = claim_state_mod.get_store().read(repo, issue, kind=kind)
    if row is None or (row.agent, row.session, row.token) != (agent, session, expected):
        raise StaleLeaseTokenError(f"lease token {token} is not current for {repo}#{kind}#{issue}")
    return row


def reset_locks() -> None:
    """Forget per-issue locks (tests)."""
    with _locks_guard:
        _issue_locks.clear()
    claim_state_mod.reset_claim_state_store()


@contextmanager
def hold_issue(repo: str, issue: int, kind: str = "issue") -> Iterator[None]:
    """Serialize job-board and claim writes for one ``repo#kind#issue`` (same lock as :func:`claim`)."""
    lock = _issue_lock(repo, issue, kind)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _issue_lock(repo: str, issue: int, kind: str = "issue") -> threading.RLock:
    key = f"{repo.casefold()}#{kind}#{issue}"
    with _locks_guard:
        return _issue_locks.setdefault(key, threading.RLock())


def _check_incomplete(data: dict[str, Any]) -> str | None:
    if data.get("complete") is False or data.get("truncated") or data.get("comment_limit_exceeded"):
        warnings = [str(w) for w in data.get("warnings") or []]
        return "; ".join(warnings) or "board comment limit reached; claim check incomplete"
    if data.get("page_limit_reached"):
        return "board page limit reached; claim check incomplete"
    count = data.get("comment_count")
    if isinstance(count, int) and count > BOARD_COMMENT_LIMIT and not data.get("complete", False):
        return f"comment count ({count}) exceeds {BOARD_COMMENT_LIMIT} without complete pagination"
    for warning in data.get("warnings") or []:
        text = str(warning)
        lowered = text.lower()
        if "page limit" in lowered or "comment limit" in lowered or "incomplete" in lowered:
            return text
    return None


def _is_non_reserving_session(sess: dict[str, Any]) -> bool:
    """Return True when a board session is blocked, handed off without paths, or status-only."""
    goals = sess.get("goals")
    paths = sess.get("paths") or []
    branch = str(sess.get("branch") or "").strip().lower()

    if isinstance(goals, dict):
        terminal_states = {"blocked", "released", "completed", "done", "idle", "stopped"}
        for key in ("state", "status"):
            val = str(goals.get(key) or "").strip().casefold()
            if val in terminal_states:
                return True

        # Departing handoff exception: restricted to sessions without active work paths
        if not paths:
            for key in ("state", "status"):
                val = str(goals.get(key) or "").strip().casefold()
                if val == "handoff" or "handoff" in val.split():
                    return True

    return not paths and branch in ("", "none")


_UNKNOWN_BOARD_PROVENANCE = "unknown board provenance"


def _configured_board_issue() -> int | None:
    """Board issue from RM config, or None when that config is absent or unreadable.

    Pre: none. Post: the configured issue, or None. Never substitutes a retired board number.
    """
    try:
        return board_config()[1]
    except (BoardConfigUnavailable, RuntimeError):
        return None


def _presence_reason(issue: int | None) -> str:
    if issue is None:
        return f"active board presence; {_UNKNOWN_BOARD_PROVENANCE}"
    return f"active board presence on RM #{issue}"


def _comment_limit_fallback(issue: int | None) -> str:
    if issue is None:
        return f"comment limit exceeded; {_UNKNOWN_BOARD_PROVENANCE}"
    return f"RM #{issue} comment limit exceeded"


def cached_board_claim(repo: str, issue: int) -> dict[str, Any] | None:
    """Board hold from the cached board read only; never fetches (read-model path, #4597)."""
    return _board_claim_override(repo, issue, allow_fetch=False)


def _board_claim_override(repo: str, issue: int, *, allow_fetch: bool = True) -> dict[str, Any] | None:
    state = board_mod.cached_board_state()
    if state is None and allow_fetch and board_mod.board_page_fetcher is not None:
        root, keys = rm_root(), {"agent_communicate", "agent_communicate:list"}
        skip_fake = (
            root
            and (resp := root / "responses.json").is_file()
            and not any(k in keys for k in json.loads(resp.read_text(encoding="utf-8")))
        )  # noqa: E501
        if not skip_fake:
            state = board_mod.read_sessions(repo)
    if state is None:
        return None
    if not state.get("available"):
        return {
            "available": False,
            "reason": str(state.get("reason") or "coordination board unavailable"),
            "held": None,
        }  # noqa: E501
    board_issue = _configured_board_issue()
    presence = _presence_reason(board_issue)
    for sess in state.get("sessions") or []:
        if str(sess.get("repo") or "").casefold() == repo.casefold() and sess.get("issue") == issue:
            if _is_non_reserving_session(sess):
                continue
            return {
                "available": True,
                "held": True,
                "agent": str(sess.get("agent") or ""),
                "session": str(sess.get("session") or ""),
                "reason": presence,
                "expires_at": sess.get("expires") or None,
            }
    if state.get("comment_limit_exceeded") or (
        not state.get("complete", True) and board_mod._comment_limit_reached(state)
    ):  # noqa: E501
        detail = "; ".join(state.get("warnings") or [_comment_limit_fallback(board_issue)])
        return {"available": False, "reason": f"coordination board incomplete ({detail})", "held": None}
    return None


def read_local(repo: str, issue: int) -> dict[str, Any]:
    """Default ``GET /claims`` lookup from the webhook-fed read model (#4597).

    Pre: ``repo`` is a non-empty bare name and ``issue`` is positive. The
    caller does not set ``CLAIMS_READ_SOURCE``; that flag does not gate this
    function.

    Post: no RM subprocess and no GitHub call, and this function does not
    raise for a stale, empty, slow, or failing model. The body always carries
    ``source``, ``as_of``, ``stale``, and ``age_sec``. ``held is True`` only
    for a fresh mirror row or a cached reserving board session. Otherwise a
    degraded read returns ``available`` false, ``held`` None, ``fail_open``
    true, and a jittered ``retry_after_s``. That answer is not a confirmed
    hold. Acquisition stays on :func:`check` and :func:`claim`, so a fail-open
    read cannot create a second reservation.
    """
    if not str(repo).strip() or issue <= 0:
        raise ValueError("read_local requires a bare repo and a positive issue")
    # Lazy import: claims_read imports this module for the cached board hold.
    from coordination import claims_read

    return claims_read.read(repo, issue)


def check(repo: str, issue: int) -> dict[str, Any]:
    """``{available, held, agent, session, reason, expires_at}``; unavailable when RM cannot answer."""
    res = run_module("check_agent_claim", "--repo", repo, "--issue", str(issue))
    data = res.json()
    if data is None or "held" not in data:
        return {"available": False, "reason": res.failure(), "held": None}
    reason = str(data.get("reason") or "")
    if reason.startswith(FAIL_OPEN_PREFIX):
        return {"available": False, "reason": f"check_agent_claim failed open ({reason})", "held": None}
    held = bool(data.get("held"))
    if not held:
        incomplete_reason = _check_incomplete(data)
        if incomplete_reason is not None:
            return {
                "available": False,
                "reason": f"check_agent_claim incomplete ({incomplete_reason})",
                "held": None,
            }
        override = _board_claim_override(repo, issue)
        if override is not None:
            return override
    return {
        "available": True,
        "held": held,
        "agent": data.get("agent") or "",
        "session": data.get("session") or "",
        "reason": reason,
        "expires_at": data.get("expires_at") or None,
    }


ROLLBACK_ATTEMPTS = 2  # bounded: runs under the per-issue lock


def _is_own(status: dict[str, Any], agent: str, session: str) -> bool:
    """Renewal needs the same agent AND session; an unknown holder or session counts as someone else."""
    holder, holder_session = status.get("agent") or "", status.get("session") or ""
    return bool(holder and holder_session) and (holder, holder_session) == (agent, session)


def _write_result(script: str, res: ScriptResult) -> dict[str, Any]:
    """Map a ``LeaseWriteResult``: ok → result; comment posted but errors → result + warnings; else raise."""
    data = res.json()
    if data is None:
        raise RMScriptError(f"{script} failed: {res.failure()}")
    errors = [str(e) for e in data.get("errors") or []]
    if data.get("ok"):
        return {"result": data, "warnings": errors}
    if data.get("comment_posted"):
        return {"result": data, "warnings": errors or [f"{script}: partial outcome"]}
    raise RMScriptError(f"{script} failed: {'; '.join(errors) or res.failure()}")


def _rollback_failed_lease_write(repo: str, issue: int, agent: str, session: str) -> str | None:
    """Remove an orphan ``claim:*`` label when the lease comment never posted (#4270 B-08).

    RM's release removes a label only for a lease comment it can find. With no comment it
    answers ``already_released`` and changes nothing; that answer also says no lease is
    current on the issue, so the label is an orphan and is deleted here directly.

    Post: ``None`` once the label is gone (RM reported ``label_updated``, or the direct
    delete succeeded); otherwise the last failure reason after ``ROLLBACK_ATTEMPTS`` tries
    (never raises, so the original lease error still propagates).
    """
    args = ("--repo", repo, "--issue", str(issue), "--agent", agent, "--session", session)
    failure = "not attempted"
    for attempt in range(1, ROLLBACK_ATTEMPTS + 1):
        try:
            res = run_module("release_agent_lease", *args, "--reason", "rollback: lease comment failed")
            data = res.json() or {}
            if data.get("label_updated"):
                return None
            if data.get("already_released"):
                gh_cli.remove_issue_label(full_repo(repo), issue, f"claim:{agent}")
                return None
            failure = res.failure()
        except Exception as exc:  # noqa: BLE001 — reported to the caller via the return value
            failure = f"{type(exc).__name__}: {exc}"
        log.warning(
            "claims: rollback release_agent_lease attempt %s/%s failed for %s#%s: %s",
            attempt,
            ROLLBACK_ATTEMPTS,
            repo,
            issue,
            failure,
        )
    return failure


def _post(repo: str, issue: int, agent: str, session: str, intent: str) -> dict[str, Any]:
    return post_lease(repo, issue, agent, session, intent, rollback_orphan_label=True)


def post_lease(
    repo: str,
    issue: int,
    agent: str,
    session: str,
    intent: str,
    *,
    ttl_hours: float | None = None,
    rollback_orphan_label: bool = False,
) -> dict[str, Any]:
    """Post an RM lease comment and ``claim:*`` label (same subprocess as :func:`claim`).

    ``rollback_orphan_label`` is for a NEW claim only: when the post set the label but never
    posted the lease comment, the label is removed again (#4270 B-08) and a failed removal is
    named in the raised ``RMScriptError``. Renewals (heartbeat) leave it False so a failed
    post never releases the valid lease being renewed.
    """
    args: list[str] = [
        "--repo",
        repo,
        "--issue",
        str(issue),
        "--agent",
        agent,
        "--session",
        session,
        "--intent",
        intent,
    ]
    if ttl_hours is not None:
        args += ["--ttl-hours", str(float(ttl_hours))]
    res = run_module("post_agent_lease", *args)
    try:
        return _write_result("post_agent_lease", res)
    except RMScriptError as exc:
        data = res.json()
        # No JSON (timeout or crash) means the label may have been written before the script died.
        label_orphaned = data is None or (data.get("label_updated") and not data.get("comment_posted"))
        if rollback_orphan_label and label_orphaned:
            failure = _rollback_failed_lease_write(repo, issue, agent, session)
            if failure is not None:
                raise RMScriptError(f"{exc}; orphan claim label rollback failed: {failure}") from exc
        raise


def claim(
    repo: str,
    issue: int,
    *,
    agent: str,
    session: str,
    intent: str,
    holder_principal: str | None = None,
    fencing_token: str | None = None,
    paths: Sequence[str] = (),
    kind: str = "issue",
    allow_renewal: bool = True,
) -> dict[str, Any]:
    """Check, then lease, serialized per ``repo#kind#issue`` in this process.

    ``kind`` (``issue`` or ``pr``) selects the lease key space (#5301): an issue
    lease and a PR lease on the same number are independent holdings and fence
    independently. ``paths`` (optional) are the files/dirs the claimant intends to
    touch; an aging PR blocks only when it is in ``repo`` and, if ``paths`` are
    given, overlaps them (#3892).

    Set ``allow_renewal=False`` for a new dispatch that must mint a distinct epoch.
    After a confirmed mirror write, raise ``StaleLeaseTokenError`` if the
    shared row no longer proves the caller holds a live epoch.
    Raises ``ClaimHeldError`` on a competing lease or a forbidden renewal, ``AgingPrBlockedError``,
    or ``RMScriptError``. A ``kind`` outside ``{issue, pr}`` raises ``ValueError`` before any I/O.
    """
    kind = claim_state_mod.normalize_kind(kind)
    with _issue_lock(repo, issue, kind):
        status = check(repo, issue)
        if not status["available"]:
            raise RMScriptError(f"check_agent_claim unavailable: {status['reason']}")
        if status["held"] and not _is_own(status, agent, session):
            held_agent = str(status.get("agent") or "")
            held_principal = f"agent-{held_agent}" if held_agent else (holder_principal or f"agent-{agent}")
            record_job_claim_activity(
                kind="conflict",
                repo=repo,
                issue=issue,
                agent=agent,
                session=session,
                holder_principal=held_principal,
                fencing_token=fencing_token,
                extra={
                    "challenger_principal": holder_principal or f"agent-{agent}",
                    "reason": str(status.get("reason") or ""),
                },
            )
            raise ClaimHeldError(status)
        if not (status["held"] and _is_own(status, agent, session)):
            aging_block = claim_blocked_by_aging_prs(agent, claim_repo=repo, claim_paths=paths, fetch=evidence_fetch)
            if aging_block is not None:
                raise AgingPrBlockedError(aging_block)
        cas = claim_state_mod.acquire_compare_and_set(
            repo, issue, agent=agent, session=session, kind=kind, allow_renewal=allow_renewal
        )
        if not cas.acquired:
            held_status = claim_state_mod.holder_status_from_row(repo, issue, cas)
            record_job_claim_activity(
                kind="conflict",
                repo=repo,
                issue=issue,
                agent=agent,
                session=session,
                holder_principal=holder_principal,
                fencing_token=fencing_token,
                extra={"reason": held_status.get("reason", ""), "storage_backend": "claim_state.sqlite"},
            )
            raise ClaimHeldError(held_status)
        try:
            posted = _post(repo, issue, agent, session, intent)
        except Exception as exc:
            claim_state_mod.keep_authoritative_claim(repo, issue, agent=agent, session=session, exc=exc)
            raise
        # The mirror may have changed even if another process closed or
        # reclaimed our epoch while the request was in flight.
        from coordination import claims_check_cache

        claims_check_cache.invalidate(repo, issue)
        row = require_lease_token(repo, issue, agent=agent, session=session, token=cas.token, kind=kind)
        if row.expires_at is None or is_expired(row.expires_at, now=time.time()):
            raise StaleLeaseTokenError(f"no live deadline for lease {cas.token} on {repo}#{kind}#{issue}")
        receipt = str(posted["result"].get("receipt") or "")
        record_job_claim_activity(
            kind="claim",
            repo=repo,
            issue=issue,
            agent=agent,
            session=session,
            holder_principal=holder_principal,
            receipt=receipt,
            fencing_token=fencing_token,
            extra={"intent": intent},
        )
    return {
        "claimed": True,
        "previous": status,
        "lease": posted["result"],
        "lease_token": cas.token,
        "kind": kind,
        "warnings": posted["warnings"],
    }


def release(
    repo: str,
    issue: int,
    *,
    agent: str,
    session: str,
    reason: str,
    holder_principal: str | None = None,
    fencing_token: str | None = None,
    lease_token: int | None = None,
    kind: str = "issue",
    force: bool = False,
    before_release: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Release the GitHub mirror, then the SQLite row in the ``kind`` key space (#5301).

    ``lease_token`` (returned by :func:`claim`) is required: a token that is not
    current in that key space raises ``StaleLeaseTokenError`` before any GitHub
    write, and omitting it raises ``MissingLeaseTokenError`` — there is no
    agent+session fallback (#5278). The only token-less close is the hub-side
    ``force=True`` path: it mirrors the release for ``agent``/``session`` and
    closes that holder's current epoch as one logged ``force_released``
    decision. A force release naming a holder who no longer holds the lease
    is refused (``StaleLeaseTokenError``, one rejected force entry) before any
    GitHub write, so it can never retire a successor's epoch.
    The optional before_release guard must be local and repeatable. Force
    closes recheck it under the writer lock after the mirror returns.
    A ``kind`` outside ``{issue, pr}`` raises ``ValueError`` before any I/O.
    """
    kind = claim_state_mod.normalize_kind(kind)
    if lease_token is None and not force:
        raise MissingLeaseTokenError(f"release of {repo}#{kind}#{issue} must name its lease token (#5278)")
    if lease_token is not None:  # refuse early: classifying the outcome below reads GitHub
        require_lease_token(repo, issue, agent=agent, session=session, token=lease_token, kind=kind)
    outcome_reason = classify_release_reason(repo, issue, agent_reason=reason)
    args = (
        "--repo",
        repo,
        "--issue",
        str(issue),
        "--agent",
        agent,
        "--session",
        session,
        "--reason",
        outcome_reason,
    )
    with _issue_lock(repo, issue, kind):
        if lease_token is not None:
            require_lease_token(repo, issue, agent=agent, session=session, token=lease_token, kind=kind)
        else:
            # A hub force close may only retire the named holder's epoch: if a
            # successor now holds the lease, log the refusal and stop before
            # any GitHub write (#5278 reviewer finding).
            store = claim_state_mod.get_store()
            current, revision = store.read_with_revision(repo, issue, kind=kind)
            if current is not None and (current.agent, current.session) != (agent, session):
                store.force_release(
                    repo,
                    issue,
                    actor=holder_principal or "hub",
                    kind=kind,
                    expected_agent=agent,
                    expected_session=session,
                    expected_revision=revision,
                )
                raise StaleLeaseTokenError(
                    f"force release for {agent}/{session} cannot close {repo}#{kind}#{issue} "
                    f"now held by {current.agent}/{current.session} (#5278)"
                )
        if before_release is not None:
            # Evidence classification can block on GitHub. Recheck the caller's
            # authority after those reads and immediately before dispatch.
            before_release()
        done = _write_result("release_agent_lease", run_module("release_agent_lease", *args))
        if lease_token is None:
            # The issue or the bus may renew while the mirror runs. Check both
            # under the claim writer lock, after all external calls have finished.
            closed = store.force_release(
                repo,
                issue,
                actor=holder_principal or "hub",
                kind=kind,
                expected_agent=agent,
                expected_session=session,
                expected_revision=revision,
                before_close=before_release,
            )
            if closed is None and (current is not None or store.read(repo, issue, kind=kind) is not None):
                raise StaleLeaseTokenError(f"claim changed during force release of {repo}#{kind}#{issue}")
        else:
            claim_state_mod.get_store().release(repo, issue, agent=agent, session=session, kind=kind, token=lease_token)
        receipt = str(done["result"].get("receipt") or "")
        activity_kind: str = "expiry" if "expired" in reason.lower() else "release"
        record_job_claim_activity(
            kind=activity_kind,  # type: ignore[arg-type]
            repo=repo,
            issue=issue,
            agent=agent,
            session=session,
            holder_principal=holder_principal,
            receipt=receipt,
            fencing_token=fencing_token,
            extra={"reason": outcome_reason, "forced": lease_token is None},
        )
    return {"released": True, "kind": kind, "result": done["result"], "warnings": done["warnings"]}
