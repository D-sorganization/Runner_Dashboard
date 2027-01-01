#!/usr/bin/env python3
"""Scheduled merge shepherd: one GraphQL pass per fleet repo, capped auto-arm."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from coordination import merge_shepherd_scan_budget as _scan_budget  # noqa: E402
from coordination.merge_shepherd_admission import (  # noqa: E402
    admission_progress,
    admission_state_path,
    advance_admission_stall,
    emit_admission_event,
    enqueue_acknowledgement_event,
    load_admission_state,
    observed_at,
    save_admission_state,
    spare_queue_capacity,
    verified_eligible_demand,
    withdraw_eligibility,
)
from coordination.merge_shepherd_comments import COMMENTS_PAGE_QUERY, complete_comments  # noqa: E402
from coordination.merge_shepherd_pass import (  # noqa: E402
    ARMED_PULL_REQUESTS_PAGE_QUERY,
    CHECK_RUNS_PAGE_QUERY,
    CHECK_SUITES_PAGE_QUERY,
    COVERAGE_PARTIAL,
    DEFAULT_FETCH_BACKOFF_SEC,
    DEFAULT_PAGE_ATTEMPTS,
    HOLDS_FETCH_TIMEOUT_SEC,
    HOLDS_STALE_STATUS,
    OPEN_PR_PAGE_LADDER,
    PASS_BUDGET_EXHAUSTED_PREFIX,
    PASS_WALL_CLOCK_BUDGET_SEC,
    QUEUE_BACKOFF_THRESHOLD,
    QUEUE_STALE_STATUS,
    REMOVAL_CHECKS_QUERY,
    RUN_AGE_CLOCK_FUTURE,
    RUN_AGE_CLOCK_UNKNOWN,
    RUN_AGE_MAX_MINUTES,
    SHEPHERD_REPOS,
    CheckRetrievalProfile,
    HoldReadRateLimiter,
    HoldsEnvelopeError,
    PassConfig,
    armed_pull_requests_has_next_page,
    collect_review_passes_from_store,
    connection_has_next_page,
    enrich_open_pr_nodes,
    graphql_nodes,
    guard_record,
    hold_read_snapshot,
    holds_envelope_problem,
    holds_gate_failed_payload,
    holds_mode_allows_live,
    holds_read_reason,
    holds_read_state,
    is_retryable_fetch_error,
    judge_run_age_clock,
    open_pr_page_query,
    open_pr_snapshot_query,
    plan_repo_disarms,
    resolve_hub_holds_policy,
    resolve_live_arming,
    resolve_merge_shepherd_review_store,
    retry_after_seconds,
    run_age_blocked_payload,
    run_merge_shepherd_pass,
    slimmer_page_size,
    stitch_armed_pull_request_pages,
    stitch_connection_pages,
    summary_to_json,
    utc_stamp,
    validate_hold_rows,
)
from coordination.merge_shepherd_requeue import merge_removal_receipts  # noqa: E402
from coordination.merge_shepherd_scan_budget import (  # noqa: E402
    CheckPageBudget,
    ScanBudgetState,
    sort_oldest_first,
)

log = logging.getLogger("merge_shepherd_pass")


REQUEST_TIMEOUT_SEC = 55
REPO_TIMEOUT_SEC = 90
REPO_SEC_PER_OPEN_PR = 4
REPO_PR_BASELINE = 10
REPO_MAX_TIMEOUT_SEC = 300
SCAN_TIMEOUT_SEC = 11 * 60
PASS_TIMEOUT_SEC = 13 * 60

#: The per-repo window verdict. A repo cut by it is renewed while its weighted cap allows.
REPO_BUDGET_EXHAUSTED = "repo_scan_budget_exhausted"
FLEET_BUDGET_EXHAUSTED = "fleet_scan_budget_exhausted"
#: Marker on the escalated error after :data:`REPO_CONSECUTIVE_CUT_LIMIT` cuts of one repo.
CONSECUTIVE_CUTS_MARKER = "consecutive_cuts"

#: Exit codes for :func:`main`. Partial coverage (any repo ``scan_complete`` is
#: False) returns :data:`EXIT_PARTIAL_COVERAGE` — distinct from hard failure
#: (:data:`EXIT_HARD_FAILURE`, real errors / arm failures / escalated cuts) and
#: from the admission-stall alert (:data:`EXIT_ADMISSION_STALL`) — so a partial
#: sweep is never silently green (exit 0). Precedence in ``main``: hard
#: failure (real errors, disarm failures, escalated cuts), then admission
#: stall, then arm failure (also :data:`EXIT_HARD_FAILURE`), then partial
#: coverage. A stall caused by repeatedly failing arms still exits
#: :data:`EXIT_ADMISSION_STALL`.
#:
#: The two pre-work gates run before any repo is read and never report success:
#: :data:`EXIT_QUEUE_STALE` when the measured clock says this run waited too long,
#: :data:`EXIT_CLOCK_UNAVAILABLE` when the clock could not be read at all, and
#: :data:`EXIT_CLOCK_FUTURE` when the clock is ahead of now. They are distinct from
#: each other and from the holds gate (:data:`EXIT_PARTIAL_COVERAGE` when a fresh
#: snapshot stood in, :data:`EXIT_HARD_FAILURE` when it did not), because a health
#: consumer must be able to tell a stale queue from an unreadable clock from a
#: nonsensical one from a failed hub read (#5205).
EXIT_OK = 0
EXIT_HARD_FAILURE = 1
EXIT_ADMISSION_STALL = 2
EXIT_PARTIAL_COVERAGE = 3
EXIT_QUEUE_STALE = 4
EXIT_CLOCK_UNAVAILABLE = 5
EXIT_CLOCK_FUTURE = 6

#: Process status each run-age refusal exits with (#5205). One table maps a verdict to
#: its code, and :func:`pass_state_for_exit_code` maps it back, so a consumer that only
#: sees ``$?`` can name the state instead of guessing.
RUN_AGE_EXIT_CODES: dict[str, int] = {
    QUEUE_STALE_STATUS: EXIT_QUEUE_STALE,
    RUN_AGE_CLOCK_UNKNOWN: EXIT_CLOCK_UNAVAILABLE,
    RUN_AGE_CLOCK_FUTURE: EXIT_CLOCK_FUTURE,
}
PASS_STATE_COMPLETED = "completed"
PASS_STATE_HARD_FAILURE = "hard_failure"

#: Consecutive per-repo budget cuts within one pass before :meth:`ScanBudget.fetch`
#: escalates. The pass keeps only in-memory cut state plus the scan-history file
#: of last-complete timestamps (no persisted cut streaks), so cross-pass
#: repetition is detected by ``scripts/check_merge_shepherd_24h.py`` instead.
REPO_CONSECUTIVE_CUT_LIMIT = 3


@dataclass(frozen=True)
class PassDeadlines:
    """Every deadline of one pass, all derived from the same monotonic origin (#5204)."""

    scan: float
    action: float
    budget: float


def pass_deadlines(start: float) -> PassDeadlines:
    """Return the scan, action and wall-clock deadlines for a pass started at ``start``.

    Pre: ``start`` is a :func:`time.monotonic` reading taken before any work.
    Post: all three deadlines share that origin; the scan and action limits keep
    their original (stricter) values when the wall-clock budget is looser than them.
    """
    shared = start + PASS_WALL_CLOCK_BUDGET_SEC
    return PassDeadlines(
        scan=min(shared, start + SCAN_TIMEOUT_SEC),
        action=min(shared, start + PASS_TIMEOUT_SEC),
        budget=shared,
    )


def repo_timeout_for_open_prs(open_pr_count: int) -> int:
    """Per-repo scan window scaled by open-PR count.

    Pre: ``open_pr_count >= 0``.
    Post: between ``REPO_TIMEOUT_SEC`` and ``REPO_MAX_TIMEOUT_SEC``, monotonic in the
    count, and always below :data:`SCAN_TIMEOUT_SEC` (< :data:`PASS_TIMEOUT_SEC` <
    the 18-minute workflow timeout). UpstreamDrift (~50 PRs) gets 250 s, not 90 s.
    """
    if open_pr_count < 0:
        raise ValueError("open_pr_count must be >= 0")
    weighted = REPO_TIMEOUT_SEC + REPO_SEC_PER_OPEN_PR * max(0, open_pr_count - REPO_PR_BASELINE)
    return min(REPO_MAX_TIMEOUT_SEC, weighted)


def _open_pr_count_from_stdout(stdout: str) -> int | None:
    """Best-effort open-PR count from one GraphQL page (``totalCount`` or node count)."""
    try:
        data = json.loads(stdout or "{}")
    except ValueError:
        return None
    repo = (data.get("data") or {}).get("repository") if isinstance(data, dict) else None
    block = repo.get("pullRequests") if isinstance(repo, Mapping) else None
    if not isinstance(block, Mapping):
        return None
    total = block.get("totalCount")
    if type(total) is int and total >= 0:  # bool is an int subclass; reject it
        return total
    nodes = block.get("nodes")
    return len(nodes) if isinstance(nodes, list) else None


def _is_budget_exhaustion_error(message: str) -> bool:
    """True for scan-budget verdicts only — real fetch/auth errors stay fatal."""
    return (
        REPO_BUDGET_EXHAUSTED in message or FLEET_BUDGET_EXHAUSTED in message or PASS_BUDGET_EXHAUSTED_PREFIX in message
    )


def _run_command(cmd: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    # The Linux fleet gh wrapper launches a child. Stop the whole process group on timeout.
    args = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]
    with subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        start_new_session=os.name == "posix",
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if sys.platform != "win32":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                proc.kill()
            raise OSError("GitHub command timed out") from None
        return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


def _post_isa18_event(payload: Mapping[str, Any]) -> None:
    """Forward one sweep event to the hub (``POST /api/v1/staff/isa18/sweep``, #4857).

    The controller must evaluate hub-side where the live agent-bus store, the push
    transport and the ``BudgetGuard`` live; a pool job's sqlite is unreachable. Missing
    hub config is logged and skipped; failures never break the arm/disarm pass.
    """
    import urllib.error
    import urllib.request

    url = os.environ.get("RUNNER_DASHBOARD_URL", "").strip()
    token = hub_fleet_token_for_holds()
    if not url or not token:
        log.warning("isa18 sweep not posted: hub not configured")
        return
    req = urllib.request.Request(
        f"{url}/api/v1/staff/isa18/sweep",
        data=json.dumps(dict(payload)).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            log.info("isa18 %s accepted by hub (HTTP %s)", payload.get("event"), resp.getcode())
    except urllib.error.HTTPError as exc:
        log.warning("isa18 %s rejected by hub: http_%s", payload.get("event"), exc.code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.warning("isa18 %s not delivered: %s", payload.get("event"), exc)


def _isa18_observer(repo: str, queue_depth: int, nodes: Sequence[Mapping[str, Any]]) -> None:
    """Classify pilot pulls and post them to the hub. Failures stay off the arm/disarm path."""
    try:
        from dataclasses import asdict

        from staff.isa18_abnormal_alarms import in_pilot, pull_from_node

        if not in_pilot(repo):
            return
        pulls = [asdict(pull_from_node(node)) for node in nodes if isinstance(node, Mapping)]
        _post_isa18_event(
            {
                "event": "repo_sweep",
                "observed_at": datetime.now(UTC).isoformat(),
                "repo": repo,
                "queue_depth": queue_depth,
                "pulls": pulls,
            }
        )
    except Exception:
        log.exception("isa18 alarm observer failed for %s", repo)


def _record_isa18_heartbeat() -> None:
    """Report shepherd liveness to the hub (#4857).

    A dry run counts as liveness: the alarm measures whether the scheduled job
    reaches the hub at all, not whether it mutates. A pass that runs in dry-run
    mode has fetched and is alive, so suppressing it would raise a false
    ``missing_heartbeat`` tier-2 alarm for a healthy shepherd.
    """
    try:
        from staff.isa18_abnormal_alarms import in_pilot

        if any(in_pilot(repo) for repo in SHEPHERD_REPOS):
            _post_isa18_event({"event": "heartbeat", "observed_at": datetime.now(UTC).isoformat()})
    except Exception:
        log.exception("isa18 shepherd heartbeat failed")


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return _run_command(cmd, timeout=REQUEST_TIMEOUT_SEC)


def _run_guard_command(cmd: Sequence[str], *, deadline: float) -> subprocess.CompletedProcess[str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return subprocess.CompletedProcess(cmd, 124, "", "fleet_pass_budget_exhausted")
    try:
        return _run_command(cmd, timeout=min(REQUEST_TIMEOUT_SEC, remaining))
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 124, "", str(exc))


class ScanBudget:
    """Share one deadline across all pages, enrichment and retries for a repo.

    The window scales with the repo's open-PR count (:func:`repo_timeout_for_open_prs`):
    the first page reveals the count, and the deadline stretches to the weighted cap.
    A repo cut by its own window is renewed while elapsed time is under that cap and
    the fleet deadline still leaves a window for a later repo. Unknown counts keep
    the legacy cap of two base windows (one renewal).

    ``pass_deadline`` is the wall-clock deadline of the whole pass, from the same
    :func:`pass_deadlines` origin as ``deadline``. This adapter — the one that also
    sets every subprocess timeout — is what :meth:`pass_exhausted` reports, so the
    last-repo check and the scan deadline can never be read from two different clocks
    (#5205).
    """

    def __init__(self, deadline: float, *, pass_deadline: float | None = None) -> None:
        self.deadline = deadline
        self.pass_deadline = pass_deadline
        self.repo = ""
        self.repo_deadline = deadline
        self._repo_started = deadline
        self._open_pr_count: int | None = None
        self._repo_cuts = 0

    def pass_exhausted(self) -> bool:
        """True once the pass wall-clock deadline of this same adapter has passed."""
        return self.pass_deadline is not None and time.monotonic() >= self.pass_deadline

    def _cap_sec(self) -> float:
        if self._open_pr_count is None:
            return 2 * REPO_TIMEOUT_SEC
        return float(repo_timeout_for_open_prs(self._open_pr_count))

    def _ceiling(self) -> float:
        """Latest deadline the current repo may hold.

        Post: never past the fleet deadline. Extensions beyond the base window
        stop :data:`REPO_TIMEOUT_SEC` short of it (the later-repo reserve), but
        the repo's own base window is never cut by that reserve, so a repo that
        starts inside the final reserve still gets the remaining fleet budget.
        """
        base_floor = min(self.deadline, self._repo_started + REPO_TIMEOUT_SEC)
        return max(self.deadline - REPO_TIMEOUT_SEC, base_floor)

    def begin_repo(self, name: str, *, open_pr_count: int | None = None) -> None:
        """Start ``name``'s window. Pre: ``open_pr_count`` is None or >= 0."""
        self.repo = name
        now = time.monotonic()
        self._repo_started = now
        self._repo_cuts = 0
        self._open_pr_count = open_pr_count
        window = (
            float(repo_timeout_for_open_prs(open_pr_count)) if open_pr_count is not None else float(REPO_TIMEOUT_SEC)
        )
        self.repo_deadline = min(self._ceiling(), now + window)

    def note_open_pr_count(self, open_pr_count: int) -> None:
        """Stretch the current window to the weighted cap for ``open_pr_count``."""
        if open_pr_count < 0:
            raise ValueError("open_pr_count must be >= 0")
        self._open_pr_count = open_pr_count if self._open_pr_count is None else max(self._open_pr_count, open_pr_count)
        desired = self._repo_started + float(repo_timeout_for_open_prs(self._open_pr_count))
        self.repo_deadline = max(self.repo_deadline, min(self._ceiling(), desired))

    def check(self) -> float:
        now = time.monotonic()
        if now >= self.deadline:
            raise OSError(FLEET_BUDGET_EXHAUSTED)
        if now >= self.repo_deadline:
            raise OSError(REPO_BUDGET_EXHAUSTED)
        return min(self.deadline, self.repo_deadline) - now

    def _renew_repo_deadline(self) -> bool:
        """Renew while under the weighted cap, reserving a base window for later repos.

        Post: the renewed deadline never passes the weighted cap or
        :meth:`_ceiling`, so it leaves :data:`REPO_TIMEOUT_SEC` of fleet budget
        after it unless the repo is still inside its own base window; a
        renewal cannot starve every later repo (the old ``now + window`` grant
        could leave only ~10 s). Returns False when no positive, reserved
        extension exists.
        """
        now = time.monotonic()
        if now - self._repo_started >= self._cap_sec():
            return False
        renewed = min(self._repo_started + self._cap_sec(), self._ceiling())
        if renewed <= now:
            return False
        self.repo_deadline = max(self.repo_deadline, renewed)
        return True

    def run(self, cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        proc = _run_command(cmd, timeout=min(REQUEST_TIMEOUT_SEC, self.check()))
        if proc.returncode == 0:
            count = _open_pr_count_from_stdout(proc.stdout or "")
            if count is not None and self.repo:
                self.note_open_pr_count(count)
        return proc

    def sleep(self, seconds: float) -> None:
        remaining = min(self.deadline, self.repo_deadline) - time.monotonic()
        if remaining > 0:
            time.sleep(min(seconds, remaining))

    def fetch(self, owner: str, name: str) -> Mapping[str, Any]:
        if self.repo != name:
            self.begin_repo(name)
        while True:
            try:
                self.check()
                payload = _graphql(owner, name, runner=self.run, sleep=self.sleep)
                self.check()
            except OSError as exc:
                if str(exc) != REPO_BUDGET_EXHAUSTED:
                    raise
                self._repo_cuts += 1
                if self._repo_cuts >= REPO_CONSECUTIVE_CUT_LIMIT:
                    raise OSError(
                        f"{REPO_BUDGET_EXHAUSTED}: {CONSECUTIVE_CUTS_MARKER} {self._repo_cuts} for {owner}/{name}"
                    ) from exc
                if not self._renew_repo_deadline():
                    raise
                log.warning(
                    "merge shepherd renewing %s/%s scan budget after its per-repo window expired",
                    owner,
                    name,
                )
                continue
            self._repo_cuts = 0
            return payload


#: A command-runner seam: production uses :func:`_default_runner`, tests inject a stub.
_Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _graphql_query(
    query: str,
    owner: str = "",
    name: str = "",
    *,
    after: str | None = None,
    number: int | None = None,
    oid: str | None = None,
    node_id: str | None = None,
    runner: _Runner = _default_runner,
    attempts: int = DEFAULT_PAGE_ATTEMPTS,
    backoff_sec: float = DEFAULT_FETCH_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
) -> Mapping[str, Any]:
    """Run one GraphQL document through ``gh``, passing only the variables it declares.

    Pre: a query whose document does not name ``$owner``/``$name`` (the ``node(id:)``
    run-page read, #4817) gets them only when the caller supplies them.
    """
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    if owner:
        cmd.extend(["-f", f"owner={owner}"])
    if name:
        cmd.extend(["-f", f"name={name}"])
    if number is not None:
        cmd.extend(["-F", f"number={number}"])
    if oid:
        cmd.extend(["-f", f"oid={oid}"])
    if node_id:
        cmd.extend(["-f", f"id={node_id}"])
    if after:
        cmd.extend(["-f", f"after={after}"])
    for attempt in range(max(1, attempts)):
        try:
            proc = runner(cmd)
            if proc.returncode != 0:
                raise OSError(proc.stderr.strip() or proc.stdout.strip() or "graphql failed")
        except OSError as exc:
            if attempt + 1 >= attempts or not is_retryable_fetch_error(str(exc)):
                raise
            hint = retry_after_seconds(str(exc))
            sleep(hint if hint is not None else backoff_sec * 2**attempt)
        else:
            break
    data = json.loads(proc.stdout or "{}")
    root = data.get("data") if isinstance(data, dict) else None
    return root if isinstance(root, Mapping) else {}


def _repository(
    query: str,
    owner: str,
    name: str,
    *,
    after: str | None = None,
    error_prefix: str,
    runner: _Runner = _default_runner,
    attempts: int = DEFAULT_PAGE_ATTEMPTS,
    backoff_sec: float = DEFAULT_FETCH_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
    node_id: str | None = None,
    root_key: str = "repository",
) -> Mapping[str, Any]:
    """Read one page's ``repository`` (or ``node``) block, retrying transport blips only.

    Post: a Mapping, or an ``error_prefix`` OSError for every verdict — unparseable payload,
    missing root block. A verdict is never retried, which is what keeps #4547's fail-closed
    polarity and #4788's checkpointed reads intact.
    """
    data = _graphql_query(
        query,
        owner,
        name,
        after=after,
        node_id=node_id,
        runner=runner,
        attempts=attempts,
        backoff_sec=backoff_sec,
        sleep=sleep,
    )
    root = data.get(root_key) if isinstance(data, Mapping) else None
    if not isinstance(root, Mapping):
        raise OSError(f"{error_prefix}:missing_{root_key}")
    return root


def _read_open_pr_pages(
    owner: str,
    name: str,
    *,
    runner: _Runner = _default_runner,
    attempts: int = DEFAULT_PAGE_ATTEMPTS,
    backoff_sec: float = DEFAULT_FETCH_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
    ladder: Sequence[int] = OPEN_PR_PAGE_LADDER,
    scan_max_pages: int | None = None,
    scan_max_prs: int | None = None,
) -> tuple[list[Mapping[str, Any]], Mapping[str, Any]]:
    """Walk a repo's open-PR connection, slimming the page when GitHub still objects.

    Pre: ``ladder`` is non-empty and descending; its first size builds page one.
    Post: ``(pages, page_one_repository)`` — page one is the snapshot document, so the
    returned repo block also carries ``mergeQueue`` and ``armedPullRequests``. At most
    ``scan_max_pages`` successful pages and ``scan_max_prs`` PR nodes are admitted
    per repo scan (#4251).

    A ``Resource limits`` answer re-reads the *same* cursor with a smaller page (#4796), so
    no PR is skipped, and the slimmer size then sticks for the rest of the walk. An
    exhausted ladder, a lost cursor or a walk past the cap raises: the repo keeps its
    ``scan_budget_exhausted`` or ``fetch_error`` scan-ledger row instead of planning
    arms on half a snapshot.
    Spending the scan budget — including a mid-page truncation on the
    final page — raises ``open_prs_scan_budget_exhausted`` before any
    page is returned, so no eligibility decision uses partial data.
    Production resumption is deliberately not offered: the next pass
    rescans oldest-first within the same bound.
    """
    if not ladder:
        raise ValueError("ladder must name at least one page size")
    state = ScanBudgetState(
        max_pages=_scan_budget.scan_max_pages() if scan_max_pages is None else scan_max_pages,
        max_prs=_scan_budget.scan_max_prs() if scan_max_prs is None else scan_max_prs,
    )
    pages: list[Mapping[str, Any]] = []
    first_repo: Mapping[str, Any] = {}
    page_size = ladder[0]
    after: str | None = None
    for _request in range(max(1, state.max_pages + len(ladder) - 1)):
        query = open_pr_page_query(page_size) if pages else open_pr_snapshot_query(page_size)
        try:
            repo = _repository(
                query,
                owner,
                name,
                after=after,
                error_prefix="open_prs_pagination_incomplete",
                runner=runner,
                attempts=attempts,
                backoff_sec=backoff_sec,
                sleep=sleep,
            )
        except OSError as exc:
            slimmer = slimmer_page_size(str(exc), page_size, ladder=ladder)
            if slimmer is None:
                raise
            log.warning(
                "merge shepherd slimming %s/%s open-PR page from first: %d to %d after a GraphQL resource limit",
                owner,
                name,
                page_size,
                slimmer,
            )
            page_size = slimmer
            continue
        block = repo.get("pullRequests")
        if not isinstance(block, Mapping):
            raise OSError("open_prs_pagination_incomplete:missing_pull_requests")
        if not pages:
            first_repo = repo
        has_next, cursor = connection_has_next_page(block)
        raw_nodes = block.get("nodes") or []
        mapping_count = sum(1 for node in raw_nodes if isinstance(node, Mapping))
        admitted = state.admit_page(raw_nodes, end_cursor=cursor, has_next=has_next)
        if state.exhausted:
            if len(admitted) < mapping_count or state.prs_seen >= state.max_prs:
                raise OSError(f"open_prs_scan_budget_exhausted:pages={state.pages_read}:prs={state.prs_seen}")
            raise OSError(f"open_prs_pagination_exceeded_pages:{state.pages_read}:prs={state.prs_seen}")
        pages.append({**block, "nodes": admitted})
        if not has_next:
            return pages, first_repo
        if not cursor:
            raise OSError("open_prs_pagination_incomplete:missing_end_cursor")
        after = cursor
    raise OSError(f"open_prs_pagination_exceeded_pages:{len(pages)}:prs={state.prs_seen}")


def _graphql(
    owner: str,
    name: str,
    *,
    runner: _Runner = _default_runner,
    attempts: int = DEFAULT_PAGE_ATTEMPTS,
    backoff_sec: float = DEFAULT_FETCH_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
    page_sizes: Sequence[int] = OPEN_PR_PAGE_LADDER,
    scan_max_pages: int | None = None,
    scan_max_prs: int | None = None,
    profile: CheckRetrievalProfile | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Mapping[str, Any]:
    """Read one repo's snapshot, checkpointing every connection across blips.

    The open-PR connection is paged at :data:`OPEN_PR_PAGE_SIZE` because one
    ``first: 100`` request is what GitHub's resource budget rejects on UpstreamDrift-sized
    repos (#4796). A gateway blip on page *n* used to discard pages 1..n-1 and re-pay the
    whole snapshot, which on UpstreamDrift costs ~50 s per read (#4547). Pages already read
    are now kept and only the failed page is asked for again. A *verdict* — an unparseable
    payload, a missing end cursor — is never retried, so #4547's fail-closed polarity
    survives (#4788).

    ``profile`` accounts the check walk: one entry per page issued, so a retried page is
    charged once in ``requests`` and again in wall-clock ``seconds`` — the retry is time,
    not a deeper walk (#4974). Omit it and the payload still reports a profile.
    """
    ledger = profile if profile is not None else CheckRetrievalProfile()
    pages, first_repo = _read_open_pr_pages(
        owner,
        name,
        runner=runner,
        attempts=attempts,
        backoff_sec=backoff_sec,
        sleep=sleep,
        ladder=page_sizes,
        scan_max_pages=scan_max_pages,
        scan_max_prs=scan_max_prs,
    )
    merged_repo = dict(first_repo)
    armed_block = merged_repo.get("armedPullRequests")
    if not isinstance(armed_block, Mapping):
        return {"repository": merged_repo}
    armed_pages: list[Mapping[str, Any]] = [armed_block]
    has_next, cursor = armed_pull_requests_has_next_page(armed_block)
    while has_next:
        if not cursor:
            raise OSError("armed_pull_requests_pagination_incomplete:missing_end_cursor")
        next_repo = _repository(
            ARMED_PULL_REQUESTS_PAGE_QUERY,
            owner,
            name,
            after=cursor,
            error_prefix="armed_pull_requests_pagination_incomplete",
            runner=runner,
            attempts=attempts,
            backoff_sec=backoff_sec,
            sleep=sleep,
        )
        next_block = next_repo.get("armedPullRequests")
        if not isinstance(next_block, Mapping):
            raise OSError("armed_pull_requests_pagination_incomplete:missing_armed_pull_requests")
        armed_pages.append(next_block)
        has_next, cursor = armed_pull_requests_has_next_page(next_block)
    merged_repo["armedPullRequests"] = stitch_armed_pull_request_pages(armed_pages)

    read = partial(_graphql_query, runner=runner, attempts=attempts, backoff_sec=backoff_sec, sleep=sleep)
    incomplete_reads: list[str] = []

    def fetch_checks(pr_number: int) -> list[Mapping[str, Any]]:
        ledger.record("removal_checks")
        payload = read(REMOVAL_CHECKS_QUERY, owner, name, number=pr_number)
        return _removal_check_events(payload)

    def fetch_suite_page(commit_oid: str, cursor: str) -> Mapping[str, Any]:
        ledger.record("suite_page", commit_oid)
        payload = read(
            CHECK_SUITES_PAGE_QUERY,
            owner,
            name,
            oid=commit_oid,
            after=cursor,
        )
        return _check_suite_page(payload)

    def fetch_run_page(suite_id: str, cursor: str) -> Mapping[str, Any]:
        """One later check-run page of a merge-group suite (#4817).

        A failed or unreadable page returns ``{}``, which leaves the suite's
        ``hasNextPage`` set: that removal alone keeps the ``incomplete_check_page``
        verdict instead of turning the whole repo into a scan error.
        """
        ledger.record("run_page", suite_id)
        try:
            payload = _repository(
                CHECK_RUNS_PAGE_QUERY,
                "",
                "",
                after=cursor,
                node_id=suite_id,
                error_prefix="check_runs_pagination_incomplete",
                root_key="node",
                runner=runner,
                attempts=attempts,
                backoff_sec=backoff_sec,
                sleep=sleep,
            )
        except (OSError, ValueError) as exc:
            incomplete_reads.append(str(exc))
            log.warning("merge shepherd could not read a check-run page of %s: %s", suite_id, exc)
            return {}
        return _check_runs_page(payload)

    def fetch_comment_page(pr_number: int, cursor: str) -> Mapping[str, Any]:
        try:
            payload = read(COMMENTS_PAGE_QUERY, owner, name, number=pr_number, after=cursor)
        except (OSError, ValueError) as exc:
            incomplete_reads.append(str(exc))
            raise
        repo = payload.get("repository") if isinstance(payload, Mapping) else None
        pull = repo.get("pullRequest") if isinstance(repo, Mapping) else None
        block = pull.get("comments") if isinstance(pull, Mapping) else None
        return block if isinstance(block, Mapping) else {}

    refreshed = dict(stitch_connection_pages(pages))
    refreshed["nodes"] = sort_oldest_first(refreshed.get("nodes") or [])
    completed = [
        complete_comments(node, fetch_comment_page)
        for node in (refreshed.get("nodes") or [])
        if isinstance(node, Mapping)
    ]
    started = clock()
    per_pr_cap = _scan_budget.check_pages_per_pr()
    refreshed["nodes"] = enrich_open_pr_nodes(
        completed,
        fetch_checks=fetch_checks,
        fetch_suite_page=fetch_suite_page,
        fetch_run_page=fetch_run_page,
        check_page_budget=CheckPageBudget(
            max_run_pages=_scan_budget.check_run_pages_per_scan(),
            max_suite_pages=_scan_budget.check_suite_pages_per_scan(),
        ),
        max_run_pages_per_pr=per_pr_cap,
        max_suite_pages_per_pr=per_pr_cap,
        on_budget_skip=ledger.record_budget_skip,
    )
    ledger.add_seconds(clock() - started)
    report = ledger.as_dict()
    if report["suite_walks_at_cap"] or report["run_walks_at_cap"] or report["budget_skipped_prs"]:
        log.warning(
            "merge shepherd %s/%s check paging stopped at its page cap: %s",
            owner,
            name,
            json.dumps(report, sort_keys=True),
        )
    merged_repo["pullRequests"] = refreshed
    payload = {"repository": merged_repo, "check_retrieval": report}
    if incomplete_reads:
        return {**payload, "incomplete_pr_reads": incomplete_reads}
    return payload


def _removal_check_events(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    repo = payload.get("repository") if isinstance(payload, Mapping) else {}
    pull = repo.get("pullRequest") if isinstance(repo, Mapping) else {}
    timeline = pull.get("timelineItems") if isinstance(pull, Mapping) else {}
    nodes = timeline.get("nodes") if isinstance(timeline, Mapping) else []
    return [node for node in nodes or [] if isinstance(node, Mapping)]


def _check_suite_page(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    repo = payload.get("repository") if isinstance(payload, Mapping) else {}
    obj = repo.get("object") if isinstance(repo, Mapping) else {}
    suites = obj.get("checkSuites") if isinstance(obj, Mapping) else {}
    if isinstance(suites, Mapping):
        return suites
    return {"nodes": [], "pageInfo": {"hasNextPage": True}}


def _check_runs_page(node_block: Mapping[str, Any]) -> Mapping[str, Any]:
    """One check-run connection from a resolved ``node(id:)`` block, or ``{}`` when unread.

    Post: an empty mapping has no ``pageInfo``, so the walker stops and the
    removal keeps its fail-closed truncation (#4817).
    """
    runs = node_block.get("checkRuns") if isinstance(node_block, Mapping) else {}
    return runs if isinstance(runs, Mapping) else {}


def _fetch_hub_holds(url: str, token: str) -> list[dict[str, Any]]:
    import http.client
    import urllib.error
    import urllib.request

    try:
        req = urllib.request.Request(
            f"{url}/api/v1/staff/holds",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=HOLDS_FETCH_TIMEOUT_SEC) as resp:  # noqa: S310
            code = resp.getcode()
            if code and code >= 400:
                raise OSError(f"http_{code}")
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise OSError(f"http_{exc.code}") from exc
    except http.client.IncompleteRead as exc:
        # A truncated body is a transport fault, retried like any other; when every
        # attempt is short the read is unavailable, never an empty hold list. The
        # fixed code says what happened without echoing exception text.
        raise OSError("incomplete_read") from exc
    except urllib.error.URLError as exc:
        # urllib's message embeds the request URL, which carries the host and any
        # credential or query string: only a fixed transport code is kept (#5205).
        raise OSError("unreachable") from exc
    except ValueError as exc:
        # A malformed URL is a configuration fault; its message also carries the
        # URL, so it is cited by code as well (#5205).
        raise OSError("invalid_url") from exc
    try:
        body = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        # A complete body that is not UTF-8 is the record's fault, not the transport's:
        # only an IncompleteRead is confirmed truncation, and only it is retried.
        raise HoldsEnvelopeError("holds_envelope_not_utf8", raw, retryable=False) from exc
    except ValueError as exc:
        raise HoldsEnvelopeError("holds_envelope_not_json", raw, retryable=False) from exc
    problem = holds_envelope_problem(body)
    if problem:
        # An incomplete or unrecognised body is not an empty hold set, and the
        # structural citation of it rides on the error into the receipt (#5205).
        raise HoldsEnvelopeError(problem, body)
    return validate_hold_rows(body["holds"])


def hub_fleet_token_for_holds() -> str:
    """Hub ``GET /api/v1/staff/holds`` accepts the fleet bearer, not a GitHub App token."""
    return os.environ.get("HUB_FLEET_TOKEN", "").strip()


@dataclass(frozen=True)
class RunAgeStamp:
    """Where a run's creation stamp came from, or why it is unknown (#5204/#5205)."""

    stamp: str | None
    source: str
    unknown_reason: str = ""


#: Explicit opt-in for the Actions API lookup of this run's creation stamp.
RUN_AGE_GUARD_ENV = "MERGE_SHEPHERD_RUN_AGE_GUARD"
#: Attempts and pause for reading the run's creation stamp from the Actions API.
RUN_AGE_API_ATTEMPTS = 2
RUN_AGE_API_BACKOFF_SEC = 0.5
RUN_AGE_API_TIMEOUT_SEC = 10.0


def resolve_run_created_at(
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    attempts: int = RUN_AGE_API_ATTEMPTS,
    backoff_sec: float = RUN_AGE_API_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
) -> RunAgeStamp:
    """Resolve the run's creation stamp from a trusted source, with bounded retries.

    ``MERGE_SHEPHERD_ENQUEUED_AT`` is the explicit operator/test override. Otherwise
    the stamp comes from the Actions API for this repository and run id; the age is
    then measured when the check executes, after setup, so callers must present it as
    an upper bound on queue wait. ``GITHUB_RUN_CREATED_AT`` is deliberately ignored:
    GitHub does not provide it, so trusting it would accept any caller-supplied time.
    """
    source_env = os.environ if env is None else env
    explicit = source_env.get("MERGE_SHEPHERD_ENQUEUED_AT", "").strip()
    if explicit:
        return RunAgeStamp(explicit, "env")
    repo = source_env.get("GITHUB_REPOSITORY", "").strip()
    run_id = source_env.get("GITHUB_RUN_ID", "").strip()
    if not repo or not run_id:
        return RunAgeStamp(None, "unknown", "no_run_id")
    # Ambient GITHUB_* variables are present in every Actions job, including the
    # test job, so the API lookup is never inferred from them: it needs this
    # explicit opt-in (set by merge-shepherd.yml) or the operator override above.
    if source_env.get(RUN_AGE_GUARD_ENV, "").strip().lower() not in {"1", "true", "yes", "on"}:
        return RunAgeStamp(None, "unknown", "guard_disabled")
    run = runner if runner is not None else lambda cmd: _run_command(cmd, timeout=RUN_AGE_API_TIMEOUT_SEC)
    cmd = ["gh", "api", f"repos/{repo}/actions/runs/{run_id}", "--jq", ".created_at"]
    reason = "no_attempt"
    for attempt in range(max(1, attempts)):
        try:
            proc = run(cmd)
        except OSError as exc:
            reason = f"gh_api_error:{exc}"
        else:
            stamp = proc.stdout.strip()
            if proc.returncode == 0 and stamp:
                return RunAgeStamp(stamp, "gh_api")
            reason = f"gh_api_exit_{proc.returncode}" if proc.returncode else "gh_api_empty"
        if attempt + 1 < max(1, attempts) and backoff_sec > 0:
            sleep(backoff_sec)
    return RunAgeStamp(None, "unknown", reason)


#: One hub endpoint is polled per pass, so a repeated read inside the pass reuses the
#: first answer instead of paying for a second transport round trip (#5205).
_HOLDS_READ_LIMITER = HoldReadRateLimiter()


def pass_state_for_exit_code(code: int) -> str:
    """Name the pass state a health consumer should report for process status ``code``.

    Post: the run-age verdict's own state for codes 4/5/6, ``completed`` for 0, and
    ``hard_failure`` for any other code, including an unknown one. Never returns
    ``completed`` for a refusal, so a future clock can never read as success.
    """
    if code == EXIT_OK:
        return PASS_STATE_COMPLETED
    for state, mapped in RUN_AGE_EXIT_CODES.items():
        if mapped == code:
            return state
    return PASS_STATE_HARD_FAILURE


def _resolve_hub_holds(
    *,
    snapshot_path: Path | None = None,
    guards: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    token = hub_fleet_token_for_holds()
    return resolve_hub_holds_policy(
        mode=os.environ.get("MERGE_SHEPHERD_HUB_HOLDS", "required"),
        dashboard_url=os.environ.get("RUNNER_DASHBOARD_URL", ""),
        token=token,
        fetch_holds=_fetch_hub_holds,
        snapshot_path=snapshot_path,
        guards=guards,
        duplicate_guard=_HOLDS_READ_LIMITER,
    )


def _revalidate_disarm(
    *,
    repo: str,
    pr: int,
    head_sha: str,
    repo_root: Path,
    holds: Sequence[Mapping[str, Any]] = (),
    runner: _Runner | None = None,
) -> bool:
    """Ask the planner whether this disarm is still wanted at this exact head.

    Reuses the pass's already-fetched ``holds`` so no extra hub read is issued
    while active hub-hold disarms stay valid at revalidation time (#5368).
    """
    owner, name = repo.split("/", 1)
    payload = _graphql(owner, name, runner=runner) if runner else _graphql(owner, name)
    nodes, _, _ = graphql_nodes(payload)
    passes = collect_review_passes_from_store(store=resolve_merge_shepherd_review_store(repo_root=repo_root), repo=name)
    actions = plan_repo_disarms(repo, nodes, skip_list=frozenset(), holds=holds, live=True, review_passes=passes)
    return any(action.pr_number == pr and action.head_sha == head_sha for action in actions)


def _disarm_via_guard(
    repo: str,
    pr: int,
    *,
    repo_root: Path,
    head_sha: str,
    detail: str = "",
    holds: Sequence[Mapping[str, Any]] = (),
    runner: _Runner | None = None,
) -> dict[str, Any]:
    _SCRIPT_DIR = str(Path(__file__).resolve().parent)
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)
    import automerge_guard  # noqa: PLC0415

    try:
        runner_kwargs = {"runner": runner} if runner else {}
        planned = automerge_guard.read_merge_disposition(repo, pr, **runner_kwargs)
        if automerge_guard.disposition_cleared(planned):
            # Neither armed nor queued: the plan is already satisfied and the guard would
            # issue no route call anyway, so do not pay its hold read and repository-wide
            # revalidation GraphQL, which can only turn a satisfied plan into a red main.
            return {
                "exit_code": 0,
                "disarmed": True,
                "already_clear": True,
                "before_auto_merge": planned.auto_merge_on,
                "before_in_merge_queue": planned.in_merge_queue,
                "after_auto_merge": planned.auto_merge_on,
                "after_in_merge_queue": planned.in_merge_queue,
            }
        before, after, verdict = automerge_guard.disarm_for_shepherd(
            repo,
            pr,
            detail=detail,
            head_sha=head_sha,
            revalidate=lambda: _revalidate_disarm(
                repo=repo, pr=pr, head_sha=head_sha, repo_root=repo_root, holds=holds, **runner_kwargs
            ),
            **runner_kwargs,
        )
    except (RuntimeError, OSError, ValueError) as exc:
        return {"exit_code": 1, "disarmed": False, "error": str(exc)}
    needed_clearing = not automerge_guard.disposition_cleared(before)
    disarmed = automerge_guard.disposition_cleared(after) if needed_clearing else True
    exit_code = 0 if disarmed else 1
    return {
        "exit_code": exit_code,
        "disarmed": disarmed,
        "hold_held": verdict.held,
        "before_auto_merge": before.auto_merge_on,
        "before_in_merge_queue": before.in_merge_queue,
        "after_auto_merge": after.auto_merge_on,
        "after_in_merge_queue": after.in_merge_queue,
    }


def _arm_via_guard(
    repo: str, pr: int, *, strategy: str, head_sha: str, repo_root: Path, runner: _Runner | None = None
) -> dict[str, Any]:
    _SCRIPT_DIR = str(Path(__file__).resolve().parent)
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)
    import automerge_guard  # noqa: PLC0415

    argv = [
        repo,
        str(pr),
        "--arm",
        f"--strategy={strategy}",
        "--require-app-token",
        "--distinct-refusal-exit",
        "--repo-root",
        str(repo_root),
    ]
    if head_sha:
        argv.extend(["--match-head-commit", head_sha])
    code = automerge_guard.main(argv, runner=runner) if runner else automerge_guard.main(argv)
    result: dict[str, Any] = {"exit_code": code, "armed": code == 0}
    if code == automerge_guard.EXIT_REQUEUE_SUPPRESSED:
        result["refused"] = True
    return result


def _step_summary_markdown(payload: dict[str, Any]) -> str:
    """Render the pass: coverage verdict, per-repo scan table, then the raw JSON.

    The table names every configured repo, including the ones the token could not read,
    so a partial sweep can never render as a clean fleet-wide queue (#4779).
    """
    ledger = [row for row in payload.get("scan_ledger") or () if isinstance(row, Mapping)]
    unreadable = [row for row in payload.get("unreadable_repos") or () if isinstance(row, Mapping)]
    scanned = [str(name) for name in payload.get("scanned_repos") or ()]
    coverage = str(payload.get("coverage_status") or COVERAGE_PARTIAL)
    lines = [
        "## Merge shepherd pass",
        "",
        f"Coverage: **{coverage}** - {len(scanned)}/{len(ledger)} repos scanned, {len(unreadable)} unreadable",
        "",
    ]
    queue_slo = payload.get("queue_slo")
    if isinstance(queue_slo, Mapping):
        hold_read = queue_slo.get("hold_read")
        hold = hold_read if isinstance(hold_read, Mapping) else {}
        scan_coverage = queue_slo.get("scan_coverage")
        scan = scan_coverage if isinstance(scan_coverage, Mapping) else {}
        age = queue_slo.get("oldest_queued_pr_age_minutes")
        lines += [
            "### Queue SLO inputs",
            "",
            f"- oldest queued PR age: **{'none' if age is None else f'{float(age):.1f}m'}**",
            f"- hold read: **{hold.get('status') or 'missing'}**"
            + (f" ({hold.get('reason')})" if hold.get("reason") else ""),
            f"- last complete 7-repo scan: **{scan.get('last_complete_fleet_scan_utc') or 'missing'}**"
            f" (freshness: {scan.get('freshness') or 'missing'})",
            f"- 7-repo scan coverage: **{scan.get('status') or COVERAGE_PARTIAL}**"
            f" ({scan.get('scanned_repos', 0)}/{scan.get('required_repos', len(SHEPHERD_REPOS))} repos)",
        ]
        masked = [str(reason) for reason in queue_slo.get("masked_reasons") or ()]
        if masked:
            lines.append(f"- **aggregate not green:** {', '.join(masked)}")
        lines.append("")
    lines += [
        "| repo | outcome | scanned_at | scan_complete | last_complete_pass_utc | reason |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    lines.extend(
        "| {} | {} | {} | {} | {} | {} |".format(
            row.get("repo"),
            row.get("outcome"),
            row.get("scanned_at"),
            json.dumps(row.get("scan_complete")),
            row.get("last_complete_pass_utc") or "",
            str(row.get("reason") or "").replace("|", "\\|"),
        )
        for row in ledger
    )
    lines.append("")
    if unreadable:
        names = ", ".join(str(row.get("repo", "")).rsplit("/", 1)[-1] for row in unreadable)
        lines.append(
            f"**Fleet queue not verified clear:** {len(unreadable)} repo(s) above could not be "
            f"read ({names}). Their open PRs and merge-queue depth are unknown for this pass, "
            "so this run says nothing about them."
        )
        lines.append("")
    inaccessible = [str(row["repo"]) for row in payload.get("inaccessible_repos") or ()]
    if inaccessible:
        lines.append(f"Skipped {len(inaccessible)} inaccessible repo(s): {', '.join(inaccessible)}")
        lines.append("")
    lines.append("```json")
    lines.append(json.dumps(payload, indent=2, sort_keys=True))
    lines.append("```")
    return "\n".join(lines) + "\n"


def _write_step_summary(payload: dict[str, Any]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(_step_summary_markdown(payload))


def _read_scan_history(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {repo: data[repo] for repo in SHEPHERD_REPOS if isinstance(data.get(repo), str)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("Merge shepherd could not read scan history: %s", exc)
    return {}


def _save_scan_history(path: Path | None, history: Mapping[str, str]) -> None:
    if path is not None and history:
        try:
            pending = path.with_suffix(".tmp")
            pending.write_text(json.dumps(dict(history), sort_keys=True), encoding="utf-8")
            pending.replace(path)
        except OSError as exc:
            log.warning("Merge shepherd could not save scan history: %s", exc)


def _record_removal_receipts(path: Path, receipts: Sequence[Mapping[str, Any]]) -> bool:
    """Fold this pass's queue-removal receipts into the store at ``path`` (#5271).

    Post: True when every receipt is stored. An unreadable store is left as it is
    and answers False, so lost history is never mistaken for "no earlier removal".
    """
    try:
        stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        if not isinstance(stored, list):
            raise ValueError("receipt store is not a list")
        merged = merge_removal_receipts(stored, receipts)
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(merged, sort_keys=True), encoding="utf-8")
        pending.replace(path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("Merge shepherd could not record removal receipts: %s", exc)
        return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--dry-run", action="store_true", help="force dry run (no arming)")
    parser.add_argument("--json", action="store_true", help="print JSON summary to stdout")
    parser.add_argument("--scan-history", type=Path, help="restore and update per-repo scan timestamps")
    parser.add_argument("--holds-snapshot", type=Path, help="path to persist and read last good hub holds snapshot")
    args = parser.parse_args(argv)
    _scan_budget.validate_budget_env_overrides()
    start = time.monotonic()
    deadlines = pass_deadlines(start)
    budget = ScanBudget(deadlines.scan, pass_deadline=deadlines.budget)
    history = _read_scan_history(args.scan_history)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    holds_mode = os.environ.get("MERGE_SHEPHERD_HUB_HOLDS", "required")
    live_requested = resolve_live_arming(
        merge_shepherd_live=os.environ.get("MERGE_SHEPHERD_LIVE", ""),
        input_dry_run=os.environ.get("INPUT_DRY_RUN", ""),
        cli_dry_run=bool(args.dry_run),
        github_event_name=os.environ.get("GITHUB_EVENT_NAME", ""),
    )
    # Live execution needs the fail-closed hold read: a pass running without holds
    # (tolerant, or a disabled alias) may plan, but must never arm or disarm (#5205).
    live = live_requested and holds_mode_allows_live(holds_mode)

    run_age_stamp = resolve_run_created_at()
    run_age = judge_run_age_clock(enqueued_at=run_age_stamp.stamp, now=observed_at())
    guards: list[dict[str, Any]] = [run_age.to_guard()]
    if live_requested and not live:
        log.warning("Merge shepherd live arming needs the required holds mode; running dry-run only")
        guards.append(guard_record("live_gate", "dry_run_only", detail="holds_mode_not_required"))
    if not run_age.eligible:
        # Unknown or nonsensical time is never "probably fine": the pass does not start,
        # and the exit code says which gate closed (#5205).
        log.warning(
            "Merge shepherd not eligible to run (%s: %s); starting no work",
            run_age.status,
            run_age.reason,
        )
        payload = run_age_blocked_payload(
            live=live,
            verdict=run_age,
            source=run_age_stamp.source,
            unknown_reason=run_age_stamp.unknown_reason,
            last_complete_passes=history,
            now=observed_at(),
        )
        _write_step_summary(payload)
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        return RUN_AGE_EXIT_CODES.get(run_age.status, EXIT_HARD_FAILURE)

    def _hold_reason(repo: str, pr: int) -> str:
        try:
            if _SCRIPT_DIR not in sys.path:
                sys.path.insert(0, _SCRIPT_DIR)
            import automerge_guard  # noqa: PLC0415

            verdict = automerge_guard.evaluate_hold(repo, pr, runner=budget.run)
            return verdict.describe() if verdict.held else ""
        except Exception as exc:  # noqa: BLE001 — fail closed at arm if hold checks break
            return f"hold_check_failed:{exc}"

    _SCRIPT_DIR = str(Path(__file__).resolve().parent)

    _record_isa18_heartbeat()
    repo_root = args.repo_root.resolve()
    config = PassConfig(
        live=live,
        dry_run=not live,
        repo_root=repo_root,
        hold_reason=_hold_reason,
        fetch_attempts=1,  # Pages already retry under the shared repo deadline.
        review_store=resolve_merge_shepherd_review_store(repo_root=repo_root),
        now=observed_at,
        isa18_observer=_isa18_observer,
        # The same adapter that enforces the scan deadline reads the pass deadline.
        pass_budget=budget,
    )
    env_snapshot = os.environ.get("MERGE_SHEPHERD_HOLDS_SNAPSHOT", "").strip()
    holds_snapshot_path: Path | None = (
        args.holds_snapshot
        if args.holds_snapshot is not None
        else (
            Path(env_snapshot)
            if env_snapshot
            else (args.scan_history.with_name(".merge-shepherd-holds-snapshot.json") if args.scan_history else None)
        )
    )
    holds, hold_error = _resolve_hub_holds(snapshot_path=holds_snapshot_path, guards=guards)
    if hold_error:
        # The receipt is the read's own guard stream (clock verdict, every attempt, one
        # terminal hold verdict) plus the actions record: never reassembled here (#5205).
        payload = holds_gate_failed_payload(
            live=live,
            reason=hold_error,
            guards=guards,
            last_complete_passes=history,
            now=observed_at(),
        )
        _write_step_summary(payload)
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        if hold_error.startswith(f"{HOLDS_STALE_STATUS}:"):
            return EXIT_PARTIAL_COVERAGE
        return EXIT_HARD_FAILURE
    summary = run_merge_shepherd_pass(
        config=config,
        fetch_graphql=budget.fetch,
        holds=holds,
    )
    summary.hold_read = hold_read_snapshot(
        hold_error or holds_read_reason(guards),
        checked_at=utc_stamp(observed_at()),
        state=holds_read_state(guards),
    )
    _save_scan_history(args.scan_history, {**history, **summary.completed_scans})
    if args.scan_history:
        # Before any arm: the removal evidence must outlive whatever this pass does next.
        _record_removal_receipts(
            args.scan_history.with_name(".merge-shepherd-removal-receipts.json"), summary.removal_receipts
        )
    executed: list[dict[str, Any]] = []
    executed_disarms: list[dict[str, Any]] = []

    action_runner = partial(_run_guard_command, deadline=deadlines.action)

    if live:
        for row in summary.disarmed:
            if row.get("dry_run"):
                continue
            result = _disarm_via_guard(
                str(row["repo"]),
                int(row["pr"]),
                repo_root=config.repo_root,
                head_sha=str(row.get("head_sha") or ""),
                detail=str(row.get("detail") or ""),
                holds=holds,
                runner=action_runner,
            )
            executed_disarms.append({"repo": row["repo"], "pr": row["pr"], **result})
        for row in summary.armed:
            if row.get("dry_run"):
                continue
            result = _arm_via_guard(
                str(row["repo"]),
                int(row["pr"]),
                strategy=str(row.get("strategy") or "squash"),
                runner=action_runner,
                head_sha=str(row.get("head_sha") or ""),
                repo_root=config.repo_root,
            )
            executed.append({"repo": row["repo"], "pr": row["pr"], **result})
            if result.get("refused"):
                # A refused head is not admission demand, or it raises a stall alert (#5668).
                withdraw_eligibility(
                    summary.admission, repo=str(row["repo"]), pr=int(row["pr"]), reason="requeue_suppressed"
                )
            ack = enqueue_acknowledgement_event(
                repo=str(row["repo"]),
                pr=int(row["pr"]),
                head_sha=str(row.get("head_sha") or ""),
                acknowledged=bool(result.get("armed")),
                exit_code=int(result.get("exit_code") or 0),
            )
            summary.admission.append(ack)
            emit_admission_event(ack)
    for ex in executed_disarms:
        log.info(
            "merge shepherd disarm repo=%s pr=%s disarmed=%s exit_code=%s",
            ex.get("repo"),
            ex.get("pr"),
            ex.get("disarmed"),
            ex.get("exit_code"),
        )
    for ex in executed:
        log.info(
            "merge shepherd arm repo=%s pr=%s armed=%s exit_code=%s",
            ex.get("repo"),
            ex.get("pr"),
            ex.get("armed"),
            ex.get("exit_code"),
        )
    qualifying = (
        live
        and verified_eligible_demand(summary.admission)
        and spare_queue_capacity(
            summary.admission,
            summary.repos,
            summary.backoff,
            threshold=QUEUE_BACKOFF_THRESHOLD,
        )
        and not admission_progress(summary.admission)
    )
    alert: dict[str, Any] | None = None
    state_path = admission_state_path()
    if state_path is not None:
        streak, alert = advance_admission_stall(
            load_admission_state(state_path),
            qualifying=qualifying,
            observed_at=observed_at(),
        )
        try:
            save_admission_state(state_path, streak)
        except OSError as exc:
            log.warning("merge shepherd could not persist admission streak: %s", exc)
    if alert:
        emit_admission_event(alert)
        print(
            "::error title=Merge shepherd admission stall::"
            "verified eligible demand and spare capacity made no admission progress "
            f"for {alert['window_minutes']} minutes ({alert['sweeps']} sweeps)",
            file=sys.stderr,
        )
    payload = summary_to_json(summary, last_complete_passes=history, now=observed_at())
    payload["live"] = live
    payload["run_age"] = {
        "status": run_age.status,
        "eligible": run_age.eligible,
        "minutes": None if run_age.age_minutes is None else round(run_age.age_minutes, 2),
        "threshold_minutes": RUN_AGE_MAX_MINUTES,
        "at_boundary": run_age.at_boundary,
        "source": run_age_stamp.source,
        "unknown_reason": run_age_stamp.unknown_reason,
        # Nothing was measured when the clock is unknown, so no bound is claimed.
        "queue_wait_is_upper_bound": run_age.age_minutes is not None,
    }
    payload["executed"] = executed
    payload["executed_disarms"] = executed_disarms
    payload["admission_stall"] = alert
    actions_taken = len(executed) + len(executed_disarms)
    guards.append(
        guard_record(
            "actions",
            "zero" if actions_taken == 0 else "taken",
            armed=len(executed),
            disarmed=len(executed_disarms),
            planned_armed=len(summary.armed),
            planned_disarmed=len(summary.disarmed),
        )
    )
    payload["guards"] = guards
    _write_step_summary(payload)
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    arm_failed = any(not ex.get("armed") and not ex.get("refused") for ex in executed)
    disarm_failed = any(not ex.get("disarmed") for ex in executed_disarms)
    fatal_errors = [e for e in summary.errors if not _is_budget_exhaustion_error(str(e))]
    budget_errors = [e for e in summary.errors if _is_budget_exhaustion_error(str(e))]
    escalated_errors = [e for e in budget_errors if CONSECUTIVE_CUTS_MARKER in str(e)]
    incomplete_repos = [
        str(row.get("repo"))
        for row in payload.get("scan_ledger") or ()
        if isinstance(row, Mapping) and row.get("scan_complete") is False
    ]
    if escalated_errors:
        log.warning(
            "merge shepherd escalating after %d consecutive cuts of the same repo: %s",
            REPO_CONSECUTIVE_CUT_LIMIT,
            escalated_errors,
        )
    if budget_errors or incomplete_repos:
        # Partial coverage is never silently green: any repo whose scan did
        # not complete (budget cut, unreadable, or otherwise) exits
        # EXIT_PARTIAL_COVERAGE below, distinct from hard failure.
        log.warning(
            "merge shepherd partial coverage: incomplete=%s budget_errors=%s (completed=%d, fatal=%d)",
            incomplete_repos,
            budget_errors,
            len(summary.completed_scans),
            len(fatal_errors),
        )
    if fatal_errors or disarm_failed or escalated_errors:
        return EXIT_HARD_FAILURE
    if alert:
        return EXIT_ADMISSION_STALL
    if arm_failed:
        return EXIT_HARD_FAILURE
    if incomplete_repos or budget_errors:
        return EXIT_PARTIAL_COVERAGE
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
