"""TTL bookkeeping for job-board claims (#2785); the rows are durable (#4270 B-09)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from coordination import claim_state as claim_state_mod
from coordination import claims as claims_mod
from coordination.board import RMScriptError
from coordination.job_board_rows import JobLeaseRow
from coordination.lease_expiry import is_expired

log = logging.getLogger("dashboard.coordination.job_board_lease")

DEFAULT_TTL_HOURS = 2.0
MIN_TTL_HOURS = 0.1
MAX_TTL_HOURS = 8.0
# An expired row whose release keeps failing is dead-lettered after this many attempts (#4270 B-11).
MAX_JOB_RELEASE_ATTEMPTS = 5


def tracked_leases() -> list[JobLeaseRow]:
    """Every job-board lease the sweeper is watching."""
    return claim_state_mod.get_store().list_job_leases()


def parse_expires(raw: str | None, *, ttl_hours: float) -> datetime:
    if raw:
        text = raw.strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return datetime.now(UTC) + timedelta(hours=ttl_hours)


def remember_lease(
    repo: str,
    issue: int,
    *,
    agent: str,
    session: str,
    fence: int,
    ttl_hours: float,
    expires_at: str | None,
    lease_token: int | None = None,
    expected: JobLeaseRow | None = None,
    clock: Callable[[], float] | None = None,
) -> None:
    expires = parse_expires(expires_at, ttl_hours=ttl_hours)
    row = JobLeaseRow(repo, issue, agent, session, fence, expires.timestamp(), ttl_hours, lease_token=lease_token)
    store = claim_state_mod.get_store()
    effective_clock = clock if clock is not None else (lambda: datetime.now(UTC).timestamp())
    if expected is not None:
        # Renewals are fenced against the verified snapshot inside the durable write (#5486).
        store.renew_job_lease(expected, row, clock=effective_clock)
    else:
        # Initial claims recheck both deadlines inside the publication transaction (#5502).
        store.put_job_lease(row, clock=effective_clock)  # a claim starts with a full retry budget


def validate_ttl(ttl_hours: float) -> None:
    if not MIN_TTL_HOURS <= ttl_hours <= MAX_TTL_HOURS:
        raise ValueError(f"ttl_hours must be between {MIN_TTL_HOURS} and {MAX_TTL_HOURS}")


def _require_job_lease(
    repo: str, issue: int, *, agent: str, session: str, fence: int, heartbeat: bool = False
) -> JobLeaseRow:
    """Check both epochs. Only release may settle an expired job."""
    from coordination import jobs as jobs_mod

    jobs_mod._require_fence(repo, issue, fence)
    row = claim_state_mod.get_store().get_job_lease(repo, issue)
    if row is None or (row.agent, row.session, row.fence) != (agent, session, fence):
        raise jobs_mod.StaleFenceError(f"session {session!r} has no matching durable lease for {repo}#{issue}")
    if row.lease_token is not None:
        claims_mod.require_lease_token(repo, issue, agent=agent, session=session, token=row.lease_token)
    elif claim_state_mod.get_store().read(repo, issue) is not None:
        # Pre-migration rows cannot prove ownership of an existing issue epoch.
        raise jobs_mod.StaleFenceError(f"unbound job lease for {repo}#{issue}")
    if heartbeat and is_expired(row.expires_at, now=datetime.now(UTC).timestamp()):
        raise jobs_mod.StaleFenceError(f"lease for {repo}#{issue} expired; acquire a new fence before heartbeating")
    return row


def verified_job_lease(
    repo: str,
    issue: int,
    *,
    agent: str,
    session: str,
    fence: int,
    heartbeat: bool = False,
    expected_expiry: float | None = None,
) -> tuple[JobLeaseRow, dict[str, Any]]:
    """Under the issue lock, check durable ownership on both sides of the remote lookup."""
    from coordination.jobs import StaleFenceError

    def current() -> JobLeaseRow:
        row = _require_job_lease(repo, issue, agent=agent, session=session, fence=fence, heartbeat=heartbeat)
        if expected_expiry is not None and row.expires_at != expected_expiry:
            raise StaleFenceError(f"lease renewed since the expiry scan for {repo}#{issue}")
        return row

    current()
    status = claims_mod.check(repo, issue)
    if not status["available"]:
        raise RMScriptError(f"check_agent_claim unavailable: {status['reason']}")
    if not status.get("held") or (status.get("agent"), status.get("session")) != (agent, session):
        raise StaleFenceError(f"session {session!r} does not hold {repo}#{issue}")
    return current(), status


def heartbeat_job(
    repo: str,
    issue: int,
    *,
    agent: str,
    session: str,
    fence: int,
    holder_principal: str | None = None,
    ttl_hours: float = DEFAULT_TTL_HOURS,
) -> dict[str, Any]:
    """Renew a live job-board lease TTL; delayed heartbeats cannot revive an expired epoch (#4598)."""
    validate_ttl(ttl_hours)
    with claims_mod.hold_issue(repo, issue):
        row, status = verified_job_lease(repo, issue, agent=agent, session=session, fence=fence, heartbeat=True)
        posted = claims_mod.post_lease(repo, issue, agent, session, "heartbeat", ttl_hours=ttl_hours)
        lease = posted["result"]
        expires_at = str(lease.get("expires_at") or status.get("expires_at") or "")
        remember_lease(
            repo,
            issue,
            agent=agent,
            session=session,
            fence=fence,
            ttl_hours=ttl_hours,
            expires_at=expires_at or None,
            lease_token=row.lease_token,
            expected=row,
        )
        # fmt: off
        return {
            "heartbeated": True, "repo": repo, "issue": issue, "session": session, "fence": fence,
            "expires_at": expires_at or None, "warnings": posted.get("warnings") or [],
        }
        # fmt: on


def sweep_expired_job_claims(*, now: datetime | None = None) -> dict[str, Any]:
    """Release heartbeated job-board leases past their TTL (#2785).

    Every expired row settles (#4270 B-11): released as its holder agent; ``forgotten``
    without a release when the job is no longer that holder's (stale fence); or, when
    the release fails, kept for a retry and dead-lettered (ERROR log, then forgotten)
    at ``MAX_JOB_RELEASE_ATTEMPTS``. One row's failure never stops the others. Rows and
    failure counts are durable, so a restart neither hides a lease from the sweeper nor
    refills the retry budget (#4270 B-09).
    """
    moment = (now or datetime.now(UTC)).timestamp()
    store = claim_state_mod.get_store()
    counts: dict[str, int] = {}
    errors: list[str] = []
    for row in store.list_job_leases():
        if not is_expired(row.expires_at, now=moment):
            continue
        try:
            outcome, error = _settle_expired(store, row)
        except Exception as exc:  # noqa: BLE001 — a store error on one row must not stop the sweep
            outcome, error = "", f"{row.repo}#{row.issue}: {exc}"
            log.warning("jobs: expiry sweep could not settle %s#%s: %s", row.repo, row.issue, exc)
        counts[outcome] = counts.get(outcome, 0) + 1
        if error:
            errors.append(error)
    return {
        "released": counts.get("released", 0),
        "errors": errors,
        "forgotten": counts.get("forgotten", 0),
        "dead_lettered": counts.get("dead_lettered", 0),
    }


def _settle_expired(store: Any, row: JobLeaseRow) -> tuple[str, str]:
    """Settle one expired row; returns ``(outcome, error)``, either of which may be empty."""
    from coordination import jobs as jobs_mod

    repo, issue, agent, session, fence = row.repo, row.issue, row.agent, row.session, row.fence
    try:
        jobs_mod.release_job(
            repo,
            issue,
            agent=agent,
            session=session,
            fence=fence,
            reason="agent_bus lease expired",
            expected_expiry=row.expires_at,
        )
        return "released", ""
    except (jobs_mod.StaleFenceError, claims_mod.StaleLeaseTokenError) as exc:
        store.forget_job_lease(row)
        log.info("jobs: expiry sweep forgot %s#%s, no longer held by %s: %s", repo, issue, session, exc)
        return "forgotten", ""
    except Exception as exc:  # noqa: BLE001 — a failed release is counted, not raised
        failures = store.count_job_release_failure(row)
        if not failures:
            log.info("jobs: expiry sweep failure for %s#%s is moot, the row was replaced: %s", repo, issue, exc)
            return "", ""
        error = f"{repo}#{issue}: {exc}"
        if failures < MAX_JOB_RELEASE_ATTEMPTS:
            log.warning("jobs: expiry sweep failed for %s#%s: %s", repo, issue, exc)
            return "", error
        store.forget_job_lease(row)
        log.error(
            "job-board sweeper dead-letter: giving up on %s#%s for session %s (agent %s) after %d failed "
            "releases; the lease stays until its own expiry: %s",
            repo, issue, session, agent, failures, exc,
        )  # fmt: skip
        return "dead_lettered", error
