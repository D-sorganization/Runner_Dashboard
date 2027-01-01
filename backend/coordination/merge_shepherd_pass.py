"""Fleet merge shepherd pass: GraphQL snapshot → eligibility → capped auto-arm (#Bob merge-rate)."""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from coordination.drain_directive_gate import (
    classify_pr_create_exemption,
    evaluate_repo_drain_gate,
    pick_drain_directive,
)
from coordination.merge_shepherd import (
    IneligibleReason,
    PRCandidate,
    ShepherdAction,
    ShepherdDecision,
    count_queue_bounces,
    evaluate_pr_shepherd_eligibility,
    get_auto_merge_flag,
    has_deterministic_failure_or_unauthorized_requeue,
    latest_bot_ejection,
    qualifying_superseding_pass,
    rank_candidates_for_shepherding,
    same_head_bot_ejection_stop,
)
from coordination.merge_shepherd_admission import (
    eligibility_event,
    emit_admission_event,
    evidence_posture,
    merge_group_start_event,
    skipped_eligibility,
)
from coordination.merge_shepherd_carry_forward import (
    FIX_PASS_ESCALATION_AUDIENCE,
    FIX_PASS_ESCALATION_MARK,
    HeadCheckFailure,
    failed_fix_passes_from_cycle,
)
from coordination.merge_shepherd_exact_head import (
    DEFAULT_REVIEW_PASS_TTL_HOURS,
    HeadReviewPass,
    HoldReasonFn,
    collect_review_passes_from_comments,
    collect_review_passes_from_github_reviews,
    collect_review_passes_from_store,
    filter_independent_store_passes,
)
from coordination.merge_shepherd_holds import MERGE_SHEPHERD_HOLD_LABELS, normalize_hold_label
from coordination.merge_shepherd_low_risk import low_risk_line_cap as default_low_risk_line_cap
from coordination.merge_shepherd_requeue import (
    MAX_CHECK_RUN_PAGES,
    MAX_CHECK_SUITE_PAGES,
    CheckPageCache,
    attach_removal_checks,
    complete_check_runs,
    complete_check_suites,
    evidence_from_node,
    removal_receipts,
    stale_hold_label_present,
)
from coordination.merge_shepherd_scan_budget import (
    DEFAULT_CHECK_PAGES_PER_PR,
    CheckPageBudget,
)
from coordination.subq_snap_shadow import observe_pr as observe_subq_snap
from head_sha import head_sha_or_empty
from priorities.directives import get_directives

# Production and the tests import this module with only backend/ on sys.path; the
# repo-root scripts package needs this explicit shim (staff_pr_hygiene.py precedent).
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import automerge_guard  # noqa: E402

log = logging.getLogger(__name__)

DrainedFn = Callable[[str, int], bool]

ORG = "D-sorganization"
SHEPHERD_REPOS: tuple[str, ...] = (
    f"{ORG}/Runner_Dashboard",
    f"{ORG}/Repository_Management",
    f"{ORG}/Gasification_Model",
    f"{ORG}/UpstreamDrift",
    f"{ORG}/AffineDrift",
    f"{ORG}/Tools",
    f"{ORG}/Tools_Private",
)
RD_REPO = f"{ORG}/Runner_Dashboard"
QUEUE_BACKOFF_THRESHOLD = 6
ARM_CAP_RD = 2
ARM_CAP_DEFAULT = 4
SHEPHERD_HOLD_LABELS = MERGE_SHEPHERD_HOLD_LABELS
# The only fetch failures that mean "this token may not read this repo": GitHub's
# 403 text for an App installation, and GraphQL's not-found for a repo it cannot see.
_REPO_ACCESS_DENIED = "Resource not accessible by integration"
_REPO_NOT_VISIBLE = re.compile(r"Could not resolve to a Repository with the name '[^']+'\.")
_PR_REF = re.compile(r"\b(?:PR\s*#|#)(\d+)\b", re.IGNORECASE)
# GitHub's own words for a request that is too big for its resource budget (#4796). gh
# repeats the line once per rejected node, so it is matched as a substring of any line.
_GRAPHQL_RESOURCE_LIMIT_MARKER = "resource limits for this query exceeded"
# Transport blips that a retry can plausibly clear: a 5xx from the API gateway and the
# Go network errors gh passes through. Deliberately excludes 401/403 and the
# pagination sentinels, which are verdicts rather than weather (#4547).
_RETRYABLE_FETCH_STATUS = re.compile(r"\bHTTP\s+50[0-4]\b", re.IGNORECASE)
#: A 429 is only weather when GitHub says how long to wait. Without the header, a rate
#: limit is the installation's quota running out and a second later attempt makes it
#: worse — so :data:`_RETRY_AFTER` gates the whole class (#4788).
_RATE_LIMIT_STATUS = re.compile(r"\bHTTP\s+429\b|rate limit", re.IGNORECASE)
_RETRY_AFTER = re.compile(r"retry[\s_-]*after\s*[:=]\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_RETRYABLE_FETCH_MARKERS = (
    "error connecting to api.github.com",
    "connection reset by peer",
    "connection refused",
    "no such host",
    "tls handshake timeout",
    "i/o timeout",
    "unexpected eof",
    "gh_app_credential: required app token refresh failed",
    "github command timed out",
    # Go's encoding/json on a body the gateway cut short. Live on 2026-11-29: runs
    # 46302445791 and 46295171469 each logged ["gh: HTTP 502", "unexpected end of JSON
    # input"] for UpstreamDrift — one continuing gateway event, whose second half was
    # unclassified and therefore fatal. It is a truncated read, never a permission answer.
    "unexpected end of json input",
)
#: Snapshot and page retries share the CLI's per-repo deadline (#4862).
DEFAULT_FETCH_ATTEMPTS = 3
DEFAULT_FETCH_BACKOFF_SEC = 1.0
#: Longer rate-limit hints are treated as quota errors (#4788).
RETRY_AFTER_CAP_SEC = 60.0
DEFAULT_PAGE_ATTEMPTS = 3

#: Per-repo scan-ledger outcomes (#4779). Every configured repo gets exactly one row per
#: pass, so a repo the token could not read can never present itself as a swept one.
SCAN_SCANNED = "scanned"
SCAN_RETRIED_OK = "retried_ok"
SCAN_UNREADABLE_ACCESS = "unreadable_access"
SCAN_FETCH_ERROR = "fetch_error"
SCAN_BUDGET_EXHAUSTED = "scan_budget_exhausted"
SCAN_OUTCOMES: frozenset[str] = frozenset(
    {SCAN_SCANNED, SCAN_RETRIED_OK, SCAN_UNREADABLE_ACCESS, SCAN_FETCH_ERROR, SCAN_BUDGET_EXHAUSTED}
)
#: Outcomes that mean the pass actually saw that repo's queue.
_SCANNED_OUTCOMES: frozenset[str] = frozenset({SCAN_SCANNED, SCAN_RETRIED_OK})
#: ``coverage_status`` values (#4779). ``partial`` is the fail-closed answer: an empty or
#: short ledger reports it, so a sweep can never be claimed by omission.
COVERAGE_COMPLETE = "complete"
COVERAGE_PARTIAL = "partial"
_UNREADABLE_REASON_FALLBACK = "unspecified fetch failure"
#: Hold-read availability (#5079). ``stale`` means a read was attempted and failed
#: (timeout/unreachable); ``missing`` means it was never configured or never recorded,
#: so an absent read can never present as ``ok``.
HOLD_READ_OK = "ok"
HOLD_READ_STALE = "stale"
HOLD_READ_MISSING = "missing"
#: A fleet scan older than this is stale: the Queue SLO must not call itself fresh on it.
FLEET_SCAN_STALE_MINUTES = 120
#: Hub holds fetch retry policy and snapshot fallback (#5204).
HOLDS_FETCH_ATTEMPTS = 3
HOLDS_FETCH_BACKOFF_SEC: tuple[float, ...] = (2.0, 4.0)
HOLDS_FETCH_TIMEOUT_SEC = 10.0
#: Worst-case wall time one holds read may spend: every attempt times out and every
#: backoff is paid. The retry loop shortens the last attempt to the remaining budget.
HOLDS_FETCH_WALL_BUDGET_SEC = HOLDS_FETCH_ATTEMPTS * HOLDS_FETCH_TIMEOUT_SEC + sum(HOLDS_FETCH_BACKOFF_SEC)
HOLDS_SNAPSHOT_MAX_AGE_MINUTES = 45.0
HOLDS_SNAPSHOT_VERSION = 1
HOLDS_STALE_STATUS = "holds_stale"
HOLDS_UNAVAILABLE_PREFIX = "holds_unavailable"
#: Accepted values of ``MERGE_SHEPHERD_HUB_HOLDS`` (#5205). ``required`` fails closed on
#: an unavailable read, ``tolerant`` continues without holds, and the disabled aliases
#: prove the read switched off. Anything else is a configuration fault, refused as
#: unavailable instead of silently taking the tolerant path.
HUB_HOLDS_MODES_DISABLED: frozenset[str] = frozenset({"", "off", "false", "0"})
HUB_HOLDS_MODE_REQUIRED = "required"
HUB_HOLDS_MODES: frozenset[str] = HUB_HOLDS_MODES_DISABLED | {HUB_HOLDS_MODE_REQUIRED, "tolerant"}


def holds_mode_allows_live(mode: str) -> bool:
    """Whether ``mode`` may execute arm/disarm actions in this pass (#5205).

    Post: True only for :data:`HUB_HOLDS_MODE_REQUIRED`, whose read fails closed before
    any planning. ``tolerant`` and the disabled aliases deliberately run without a hold
    set, so they are dry-run only: a pass that did not require its hold read must never
    execute. An unknown mode is not required either; the read refuses it first.
    """
    return mode.strip().lower() == HUB_HOLDS_MODE_REQUIRED


#: Pass wall-clock budget checked between repositories (#5204).
PASS_WALL_CLOCK_BUDGET_SEC = 14 * 60
PASS_BUDGET_EXHAUSTED_PREFIX = "pass_budget_exhausted"
#: Run-age guard before starting work (#5204). The age is measured from the run's
#: creation stamp when the check executes, so it is an upper bound on queue wait.
QUEUE_STALE_STATUS = "queue_stale"
#: Two scheduled cron intervals (``merge-shepherd.yml`` runs every 20 minutes).
#: At half an interval, ordinary ``d-sorg-fleet-bulk`` queue waits refused the
#: pass before it scanned (``queue_stale: 16.0m>=10.0m``; 118 of 477 scheduled
#: runs failed 2026-12-19..25, #5367). At one interval the same refusal
#: persisted: measured creation-to-job-start waits on 2026-12-25 were
#: 21.3m / 26.9m / 28.4m for the refused runs (successful runs waited
#: 0.9-8.6m, #5367). Decisions are still made fresh at execution
#: (exact-head and hub-hold reads), so a run queued within two ticks is
#: not acting on stale evidence; a run older than that is superseded by
#: later scheduled runs and still refuses.
RUN_AGE_MAX_MINUTES = 40.0
#: Widest accepted run-age threshold: one day. Larger values would disable
#: the guard in practice, so :func:`judge_run_age_clock` refuses them.
RUN_AGE_MAX_MINUTES_LIMIT = 1440.0
#: Run-age eligibility verdicts (#5205). Only :data:`RUN_AGE_ELIGIBLE` may start a pass:
#: an unknown or nonsensical clock is not evidence of a young run, so it blocks work
#: instead of continuing on a guess ("probably fine" is never an eligibility verdict).
RUN_AGE_ELIGIBLE = "eligible"
RUN_AGE_CLOCK_UNKNOWN = "clock_unknown"
RUN_AGE_CLOCK_FUTURE = "clock_future"
#: Hold-read transport verdicts (#5205). A read the caller stopped waiting for is a
#: ``timeout``: the worker is abandoned, never cancelled, and a late answer is discarded.
HOLD_READ_UNREACHABLE = "unreachable"
HOLD_READ_TIMEOUT = "timeout"
#: Transport verdicts for a read that never hit the wire (disabled) or whose verdict
#: was not handed to the consumer (#5205); neither is ever reported as ``ok``.
HOLD_TRANSPORT_NONE = "none"
HOLD_TRANSPORT_UNKNOWN = "unknown"
#: A hold row the reader could not interpret (#5205). It is a failed read, never an
#: empty hold list: an unreadable record must not look like a verified "no hold".
HOLD_READ_UNPARSEABLE = "unparseable"
HOLD_TRANSPORT_LATE_IGNORED = "late_response_ignored"
HOLDS_DUPLICATE_READ = "duplicate_read_suppressed"
HOLD_READ_OK = "ok"
HOLD_READ_SNAPSHOT = "snapshot"
#: A hold read proven switched off by configuration (#5205). It is its own terminal:
#: "nobody asked for holds" is neither a successful read nor an outage.
HOLD_READ_DISABLED = "disabled"
#: The three states a health consumer may report for the hold read (#5205). A pass
#: that collapses any two of them can present an outage as a clean bill of health.
HOLDS_STATE_READ = "read"
HOLDS_STATE_DISABLED = "disabled"
HOLDS_STATE_UNAVAILABLE = "unavailable"
#: Terminal ``holds_read`` status -> health state. Every terminal maps, so a state is
#: never guessed from prose.
HOLDS_STATE_BY_TERMINAL: dict[str, str] = {
    HOLD_READ_OK: HOLDS_STATE_READ,
    HOLD_READ_SNAPSHOT: HOLDS_STATE_READ,
    HOLD_READ_DISABLED: HOLDS_STATE_DISABLED,
    HOLDS_UNAVAILABLE_PREFIX: HOLDS_STATE_UNAVAILABLE,
}
#: Statuses that end a hold read. Every other ``holds_read`` record is an attempt on
#: the way to one of these, so a receipt carries exactly one of them per pass.
HOLD_READ_TERMINAL_STATUSES = frozenset(HOLDS_STATE_BY_TERMINAL)
#: Canonical hub hold-row vocabulary (#5205), matching ``backend/staff/holds.py``:
#: ``applies_to`` holds role names, ``*`` or ``repo:<name>``, and ``kind`` is one of two.
HOLD_KINDS: frozenset[str] = frozenset({"guardrail", "schedule"})
HOLD_SCOPE_ALL = "*"
HOLD_SCOPE_REPO_PREFIX = "repo:"
#: One canonical scope token: a hub role name, a repo name or ``*``. No spaces/colons.
_HOLD_SCOPE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def utc_stamp(moment: datetime) -> str:
    """Post: ``moment`` as a second-precision UTC ISO-8601 stamp ending in ``Z``."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: GitHub's per-query resource budget is on the rows a request actually materialises, not
#: only the :data:`GRAPHQL_NODE_LIMIT` ceiling below. Replayed live on 2026-11-29 (#4796):
#: UpstreamDrift's 60+ open PRs made the ``first: 100`` snapshot fail ~47 PR nodes deep —
#: every remaining node came back ``Resource limits for this query exceeded.`` on its
#: ``comments.nodes``/``reviews.nodes``/``timelineItems.nodes`` — while the same document at
#: ``first: 25`` returned whole pages. So the *outer* connection is paged; the inner windows
#: stay as they are because they carry the verdict evidence (#4782) and the queue read-back
#: (#4789), and shrinking either one would change what the shepherd can prove about a PR.
OPEN_PR_PAGE_SIZE = 25
#: The armed alias selects two scalar fields per node, so a 100-row page costs a fraction of
#: an open-PR page and one read still covers the fleet's whole armed set (#4265).
ARMED_PR_PAGE_SIZE = 100
#: Only ``totalCount`` is ever read off the merge queue, so the connection asks for one row.
OPEN_PR_MERGE_QUEUE_PAGE_SIZE = 1
#: Page sizes the driver walks, descending, when a page still trips the budget. Five PRs at
#: the full inner windows charges 806 rows, well under the observed cutoff.
OPEN_PR_PAGE_LADDER: tuple[int, ...] = (OPEN_PR_PAGE_SIZE, 10, 5)
#: Worst-case connection rows one snapshot page may charge, measured with
#: :func:`graphql_connection_node_count`: ``first: 25`` charges 3,626 and the live-rejected
#: ``first: 100`` charges 14,201, so 5,000 accepts the proven shape and refuses anything
#: near the cutoff (~47 fat PRs ≈ 6,700 rows).
OPEN_PR_PAGE_BUDGET = 5_000
#: Requests allowed per repo for the open-PR walk. The bound is on requests, not pages,
#: because each request costs up to ~50 s and merge-shepherd.yml caps the job at 15 minutes;
#: 20 × 25 PRs also covers the fleet's largest backlog. A walk longer than this fails closed
#: instead of looping (the same bound RD#4774 chose for review-arm intake).
OPEN_PR_MAX_PAGES = 20

_OPEN_PR_NODE_SELECTION = """        number
        title
        isDraft
        mergeable
        mergeStateStatus
        reviewDecision
        headRefOid
        author { login }
        body
        createdAt
        lastEditedAt
        additions
        deletions
        labels(first: 30) { nodes { name } }
        files(first: 50) {
          pageInfo { hasNextPage }
          nodes { path }
        }
        autoMergeRequest { enabledAt }
        mergeQueueEntry { position state enqueuedAt }
        commits(last: 20) {
          pageInfo { hasPreviousPage }
          nodes {
            commit {
              oid
              committedDate
              messageHeadline
              messageBody
              author { user { login } }
              statusCheckRollup { state }
            }
          }
        }
        timelineItems(last: 20, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) {
          pageInfo { hasPreviousPage hasNextPage }
          nodes {
            ... on RemovedFromMergeQueueEvent {
              createdAt
              reason
              actor { login }
              beforeCommit { oid }
            }
          }
        }
        readyForReviewEvents: timelineItems(last: 1, itemTypes: [READY_FOR_REVIEW_EVENT]) {
          nodes {
            ... on ReadyForReviewEvent { createdAt }
          }
        }
        comments(last: 10) {
          totalCount
          pageInfo { hasPreviousPage hasNextPage startCursor }
          nodes {
            id
            body
            createdAt
            author { login }
          }
        }
        reviews(last: 10) {
          totalCount
          pageInfo { hasPreviousPage hasNextPage }
          nodes {
            state
            body
            submittedAt
            author { login }
            commit { oid }
          }
        }
"""

_ARMED_NODE_SELECTION = """        number
        autoMergeRequest { enabledAt }
"""


def _check_page_size(page_size: int) -> None:
    """Pre: ``page_size`` is a GitHub connection page size (1..:data:`ARMED_PR_PAGE_SIZE`)."""
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise ValueError(f"page_size must be an int, got {page_size!r}")
    if not 1 <= page_size <= ARMED_PR_PAGE_SIZE:
        raise ValueError(f"page_size must be 1..{ARMED_PR_PAGE_SIZE}, got {page_size}")


def _connection(alias: str, page_size: int, *, after: bool, selection: str) -> str:
    cursor = ", after: $after" if after else ""
    return (
        f"    {alias}pullRequests(states: OPEN, first: {page_size}{cursor}, "
        "orderBy: {field: CREATED_AT, direction: ASC}) {\n"
        "      totalCount\n"
        "      pageInfo { hasNextPage endCursor }\n"
        "      nodes {\n"
        f"{selection}"
        "      }\n"
        "    }\n"
    )


def open_pr_snapshot_query(page_size: int = OPEN_PR_PAGE_SIZE) -> str:
    """Build page one of a repo's snapshot: queue depth, armed PRs and ``page_size`` open PRs.

    Pre: ``page_size`` is 1..:data:`ARMED_PR_PAGE_SIZE`.
    Post: every page of :data:`OPEN_PR_PAGE_LADDER` fits :data:`OPEN_PR_PAGE_BUDGET` rows,
    and the document always carries ``pageInfo`` so a short read cannot pass as complete.
    """
    _check_page_size(page_size)
    return (
        "query($owner: String!, $name: String!) {\n"
        "  repository(owner: $owner, name: $name) {\n"
        "    mergeQueue {\n"
        f"      entries(first: {OPEN_PR_MERGE_QUEUE_PAGE_SIZE}) {{ totalCount }}\n"
        "    }\n"
        + _connection("armedPullRequests: ", ARMED_PR_PAGE_SIZE, after=False, selection=_ARMED_NODE_SELECTION)
        + _connection("", page_size, after=False, selection=_OPEN_PR_NODE_SELECTION)
        + "  }\n}\n"
    )


def open_pr_page_query(page_size: int = OPEN_PR_PAGE_SIZE) -> str:
    """Build a later open-PR page after ``$after``: identical node selection, nothing else."""
    _check_page_size(page_size)
    return (
        "query($owner: String!, $name: String!, $after: String) {\n"
        "  repository(owner: $owner, name: $name) {\n"
        + _connection("", page_size, after=True, selection=_OPEN_PR_NODE_SELECTION)
        + "  }\n}\n"
    )


OPEN_PRS_QUERY = open_pr_snapshot_query()
OPEN_PRS_PAGE_QUERY = open_pr_page_query()

ARMED_PULL_REQUESTS_PAGE_QUERY = (
    "query($owner: String!, $name: String!, $after: String) {\n"
    "  repository(owner: $owner, name: $name) {\n"
    + _connection("armedPullRequests: ", ARMED_PR_PAGE_SIZE, after=True, selection=_ARMED_NODE_SELECTION)
    + "  }\n}\n"
)

# Check runs stay off the 100-PR snapshot. Nested ``first`` limits multiply, and
# 100 PRs × 100 removals × 20 suites × 20 runs is 4,000,000 nodes. GitHub rejects
# a query above 500,000.
GRAPHQL_NODE_LIMIT = 500_000

REMOVAL_CHECKS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      timelineItems(last: 20, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) {
        nodes {
          ... on RemovedFromMergeQueueEvent {
            createdAt
            beforeCommit {
              oid
              checkSuites(first: 20) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  id
                  conclusion
                  workflowRun { event databaseId }
                  checkRuns(first: 20) {
                    totalCount
                    pageInfo { hasNextPage endCursor }
                    nodes { name conclusion title summary }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

CHECK_SUITES_PAGE_QUERY = """
query($owner: String!, $name: String!, $oid: GitObjectID!, $after: String) {
  repository(owner: $owner, name: $name) {
    object(oid: $oid) {
      ... on Commit {
        checkSuites(first: 20, after: $after) {
          pageInfo { hasNextPage endCursor }
          nodes {
            id
            conclusion
            workflowRun { event databaseId }
            checkRuns(first: 20) {
              totalCount
              pageInfo { hasNextPage endCursor }
              nodes { name conclusion title summary }
            }
          }
        }
      }
    }
  }
}
"""

# A merge-group suite can carry far more runs than one page (RD#4817: UpstreamDrift
# commits top 50-100 runs, and page one alone made ``checks_truncated`` lie).
# ``CheckSuite`` is a Node, so a later run page is addressed by the suite's global id.
CHECK_RUNS_PAGE_QUERY = """
query($id: ID!, $after: String) {
  node(id: $id) {
    ... on CheckSuite {
      checkRuns(first: 20, after: $after) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes { name conclusion title summary }
      }
    }
  }
}
"""


def graphql_connection_node_count(query: str) -> int:
    """Maximum nodes GitHub will charge for nested ``first``/``last`` connections.

    Pre: ``query`` is a GraphQL document.
    Post: each connection adds the product of its limit and its ancestor limits.
    A brace that is not a connection does not add nodes and does not reset the
    product. The result is the sum of those products.
    """
    stack: list[int] = []
    total = 0
    for index, char in enumerate(query):
        if char == "{":
            limit = _connection_limit_before(query, index)
            parent = stack[-1] if stack else 1
            product = parent * limit if limit else parent
            if limit:
                total += product
            stack.append(product)
        elif char == "}" and stack:
            stack.pop()
    return total


def _connection_limit_before(query: str, brace_at: int) -> int:
    cursor = brace_at - 1
    while cursor >= 0 and query[cursor].isspace():
        cursor -= 1
    if cursor < 0 or query[cursor] != ")":
        return 0
    depth = 0
    end = cursor
    while cursor >= 0:
        if query[cursor] == ")":
            depth += 1
        elif query[cursor] == "(":
            depth -= 1
            if depth == 0:
                group = query[cursor : end + 1]
                limits = [int(value) for value in re.findall(r"(?:first|last)\s*:\s*(\d+)", group)]
                return max(limits) if limits else 0
        cursor -= 1
    return 0


#: Rows GitHub charges for one request of each kind the check walk issues, measured from
#: the document itself. The open-PR snapshot has :data:`OPEN_PR_PAGE_BUDGET`; the check
#: walk had no cost model, so nothing priced the requests its page caps authorise (#4974).
CHECK_RETRIEVAL_ROWS: dict[str, int] = {
    "removal_checks": graphql_connection_node_count(REMOVAL_CHECKS_QUERY),
    "suite_page": graphql_connection_node_count(CHECK_SUITES_PAGE_QUERY),
    "run_page": graphql_connection_node_count(CHECK_RUNS_PAGE_QUERY),
}


@dataclass
class CheckRetrievalProfile:
    """What one repository's check walk actually spent, so a budget change needs evidence.

    Pre: the driver records every check request it issues, each paged request under the
    id of the connection it pages.
    Post: :attr:`requests` counts the GraphQL reads and :meth:`rows_charged` prices them
    with :data:`CHECK_RETRIEVAL_ROWS`. ``*_walks_at_cap`` counts walks that stopped
    exactly at :data:`MAX_CHECK_SUITE_PAGES` / :data:`MAX_CHECK_RUN_PAGES` — those alone
    say a larger page budget could change a verdict instead of only costing more requests.
    """

    removal_checks: int = 0
    suite_pages: dict[str, int] = field(default_factory=dict)
    run_pages: dict[str, int] = field(default_factory=dict)
    budget_skipped_prs: list[int] = field(default_factory=list)
    seconds: float = 0.0

    def record(self, kind: str, key: str = "") -> None:
        """Charge one issued request of ``kind``.

        Pre: ``kind`` is priced in :data:`CHECK_RETRIEVAL_ROWS`; a paged kind requires a
        non-empty ``key`` naming the commit or suite being paged.
        Post: the kind's count rises by one, and a paged key's own walk length by one.
        """
        if kind not in CHECK_RETRIEVAL_ROWS:
            raise ValueError(f"unknown check-retrieval kind: {kind!r}")
        if kind == "removal_checks":
            self.removal_checks += 1
            return
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{kind} needs the non-empty key of the connection it pages, got {key!r}")
        buckets = self.suite_pages if kind == "suite_page" else self.run_pages
        ident = key.strip()
        buckets[ident] = buckets.get(ident, 0) + 1

    def record_budget_skip(self, pr_number: int) -> None:
        """Record a PR whose check-page enrichment was cut by a page budget."""
        if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number < 1:
            raise ValueError(f"pr_number must be a positive int, got {pr_number!r}")
        self.budget_skipped_prs.append(pr_number)

    def add_seconds(self, seconds: float) -> None:
        """Charge wall-clock the walk consumed. Pre: a finite, non-negative span."""
        value = float(seconds)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"seconds must be a finite non-negative span, got {seconds!r}")
        self.seconds += value

    @property
    def requests(self) -> int:
        return self.removal_checks + sum(self.suite_pages.values()) + sum(self.run_pages.values())

    def rows_charged(self) -> int:
        return (
            self.removal_checks * CHECK_RETRIEVAL_ROWS["removal_checks"]
            + sum(self.suite_pages.values()) * CHECK_RETRIEVAL_ROWS["suite_page"]
            + sum(self.run_pages.values()) * CHECK_RETRIEVAL_ROWS["run_page"]
        )

    def as_dict(self) -> dict[str, Any]:
        """Post: JSON-serialisable, safe for a workflow summary."""
        return {
            "requests": self.requests,
            "rows": self.rows_charged(),
            "seconds": round(self.seconds, 3),
            "removal_checks": self.removal_checks,
            "suite_pages": sum(self.suite_pages.values()),
            "run_pages": sum(self.run_pages.values()),
            "suite_walks": len(self.suite_pages),
            "run_walks": len(self.run_pages),
            "suite_walks_at_cap": sum(1 for n in self.suite_pages.values() if n >= MAX_CHECK_SUITE_PAGES),
            "run_walks_at_cap": sum(1 for n in self.run_pages.values() if n >= MAX_CHECK_RUN_PAGES),
            "budget_skipped_prs": sorted(set(self.budget_skipped_prs)),
        }


def _check_walk_terminal(node: Mapping[str, Any]) -> bool:
    """True when no later check page can change this PR's verdict (#5312 scope 2).

    Reads the GraphQL snapshot fields the pass actually selects: ``isDraft``,
    ``reviewDecision`` and hold ``labels``. A ``BLOCKED`` merge state is not
    terminal — it covers failing/pending checks whose removal verdict needs
    the walk — so it (and unknown states) still walk.
    """
    if node.get("isDraft"):
        return True
    changes_requested = str(node.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED"
    if changes_requested and not _only_older_head_change_requests(node):
        return True
    return bool(label_blocks_shepherd(node))


def _node_has_queue_removal(node: Mapping[str, Any]) -> bool:
    timeline = node.get("timelineItems")
    events = timeline.get("nodes") if isinstance(timeline, Mapping) else ()
    return any(isinstance(event, Mapping) and event.get("createdAt") and event.get("reason") for event in events or [])


def enrich_open_pr_nodes(
    nodes: Sequence[Mapping[str, Any]],
    *,
    fetch_checks: Callable[[int], Sequence[Mapping[str, Any]]],
    fetch_suite_page: Callable[[str, str], Mapping[str, Any]],
    fetch_run_page: Callable[[str, str], Mapping[str, Any]] | None = None,
    check_page_budget: CheckPageBudget | None = None,
    max_run_pages_per_pr: int | None = None,
    max_suite_pages_per_pr: int | None = None,
    on_budget_skip: Callable[[int], None] | None = None,
) -> list[Any]:
    """Attach per-PR removal checks and follow every check page before eligibility.

    Pre: ``fetch_checks(pr_number)`` returns removal events for that PR.
    ``fetch_suite_page(oid, cursor)`` returns one later check-suite page.
    ``fetch_run_page(suite_id, cursor)``, when given, returns one later check-run
    page of that suite (#4817). ``check_page_budget`` caps total enrichment
    pages for the scan; the per-PR caps bound one PR's share. All three are
    optional so existing callers keep the per-suite caps alone (#4251).
    Post: a PR with no queue removal is unchanged. A removal's unread suite or
    run page stays ``hasNextPage`` so eligibility fails closed. A spent
    budget issues no further page requests and notifies ``on_budget_skip``.
    A terminal PR (draft, changes-requested on the current head or unproven
    as superseded, or hold-labelled) keeps the
    removal read and the pages already on the snapshot but walks no later
    page: no planner reads it for a verdict, so the page buys nothing
    (#5312). A ``BLOCKED`` merge state still walks — failing or pending
    checks are exactly what its removal verdict needs.
    Check pages are shared across every PR in one call, because a page is
    addressed by its connection — two PRs carrying the same merge-group
    commit or suite ask for the same page (#5312).
    """

    def admit(per_pr: CheckPageBudget, pr_number: int, kind: str) -> bool:
        total_run_spent = check_page_budget is not None and check_page_budget.run_exhausted
        total_suite_spent = check_page_budget is not None and check_page_budget.suite_exhausted
        if kind == "run" and (per_pr.run_exhausted or total_run_spent):
            if on_budget_skip is not None:
                on_budget_skip(pr_number)
            return False
        if kind == "suite" and (per_pr.suite_exhausted or total_suite_spent):
            if on_budget_skip is not None:
                on_budget_skip(pr_number)
            return False
        if kind == "run":
            per_pr.admit_run()
            if check_page_budget is not None:
                check_page_budget.admit_run()
        else:
            per_pr.admit_suite()
            if check_page_budget is not None:
                check_page_budget.admit_suite()
        return True

    suite_page_cache: CheckPageCache = {}
    run_page_cache: CheckPageCache = {}
    enriched: list[Any] = []
    for node in nodes:
        if not isinstance(node, Mapping) or not _node_has_queue_removal(node):
            enriched.append(node)
            continue
        bounded = (
            check_page_budget is not None or max_run_pages_per_pr is not None or max_suite_pages_per_pr is not None
        )
        per_pr_default = DEFAULT_CHECK_PAGES_PER_PR if bounded else None
        per_pr = CheckPageBudget(
            max_run_pages=max_run_pages_per_pr if max_run_pages_per_pr is not None else per_pr_default,
            max_suite_pages=max_suite_pages_per_pr if max_suite_pages_per_pr is not None else per_pr_default,
        )
        pr_number = int(node["number"])
        merged = attach_removal_checks(node, fetch_checks(pr_number))
        timeline = dict(merged.get("timelineItems") or {})
        events: list[Any] = []
        walk_pages = not _check_walk_terminal(node)

        def admit_suite_page(bound: CheckPageBudget = per_pr, num: int = pr_number) -> bool:
            return admit(bound, num, "suite")

        def admit_run_page(bound: CheckPageBudget = per_pr, num: int = pr_number) -> bool:
            return admit(bound, num, "run")

        for event in timeline.get("nodes") or []:
            if isinstance(event, Mapping):
                if not walk_pages:
                    events.append(dict(event))
                    continue
                completed = complete_check_suites(
                    event, fetch_suite_page, admit_page=admit_suite_page, page_cache=suite_page_cache
                )
                if fetch_run_page is not None:
                    completed = complete_check_runs(
                        completed, fetch_run_page, admit_page=admit_run_page, page_cache=run_page_cache
                    )
                events.append(completed)
            else:
                events.append(event)
        timeline["nodes"] = events
        merged["timelineItems"] = timeline
        enriched.append(merged)
    return enriched


@dataclass(frozen=True)
class SkipPr:
    repo: str
    number: int


class PassBudget(Protocol):
    """The clock a pass asks between repositories (#5205).

    Production is ``scripts.merge_shepherd_pass.ScanBudget`` — the same adapter that
    enforces the per-repo and scan deadlines — so one object owns every deadline of a
    pass and a test cannot prove the wiring with a double the script never uses.
    """

    def pass_exhausted(self) -> bool:
        """True once the pass wall-clock deadline has passed."""
        ...


@dataclass
class PassConfig:
    live: bool = False
    dry_run: bool = True
    repo_root: Path = field(default_factory=Path.cwd)
    skip_path: Path | None = None
    low_risk_line_cap: int = field(default_factory=default_low_risk_line_cap)
    review_pass_ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS
    hold_reason: HoldReasonFn | None = None
    review_store: object | None = None
    #: ``(owner/repo, open PR count) -> drained``; asked only while the drain gate is on.
    is_drained: DrainedFn | None = None
    #: Fetch attempts per repo for the read-only snapshot, retried only on transient
    #: failures classified by :func:`is_retryable_fetch_error` (#4547).
    fetch_attempts: int = DEFAULT_FETCH_ATTEMPTS
    fetch_backoff_sec: float = DEFAULT_FETCH_BACKOFF_SEC
    #: Longest server-requested wait the pass will honour (#4788).
    retry_after_cap_sec: float = RETRY_AFTER_CAP_SEC
    sleep: Callable[[float], None] = time.sleep
    rng: Callable[[], float] = random.random
    #: Clock for the per-repo scan ledger's ``scanned_at`` (#4779); injectable so a test
    #: can prove the timestamp is the attempt time rather than a render-time ``now()``.
    now: Callable[[], datetime] = _utc_now
    #: Optional ISA-18.2 observer ``(repo, queue_depth, nodes)`` (#4857). Failures are logged,
    #: never turned into arm, requeue, or hold mutations.
    isa18_observer: Callable[[str, int, Sequence[Mapping[str, Any]]], None] | None = None
    #: The pass clock, asked between repositories (#5204/#5205). Production passes the
    #: same ``ScanBudget`` that enforces the scan deadline, so the last-repo and scan
    #: limits are read from one adapter and one monotonic origin. ``None`` disables it.
    pass_budget: PassBudget | None = None


#: Set to 1/true/yes/on to stop the shepherd arming non-exempt PRs in a drained repository.
#: Off by default: turning it on changes fleet merge gating (#4249 B-04).
DRAIN_GATE_ENV = "MERGE_SHEPHERD_DRAIN_GATE"


def drain_gate_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True when the environment turns the shepherd's drain gate on."""
    source = os.environ if env is None else env
    return source.get(DRAIN_GATE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def directive_drained(repo: str, open_prs: int) -> bool:
    """Default drain source: an active operator drain-mode directive for ``repo`` (#3915)."""
    bare = repo.rsplit("/", 1)[-1]
    directive = pick_drain_directive(get_directives().active(), bare)
    return bool(evaluate_repo_drain_gate(open_pr_count=open_prs, directive=directive)["drained"])


@dataclass(frozen=True)
class PassAction:
    repo: str
    pr_number: int
    head_sha: str
    strategy: str
    dry_run: bool
    detail: str
    eligibility: str = ""
    kind: str = "arm"


@dataclass
class PassSummary:
    repos: list[dict[str, Any]] = field(default_factory=list)
    armed: list[dict[str, Any]] = field(default_factory=list)
    disarmed: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    backoff: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    inaccessible_repos: list[dict[str, str]] = field(default_factory=list)
    #: Per-repo record of fetches that hit a transient gh failure and were retried (#4547).
    fetch_retries: list[dict[str, Any]] = field(default_factory=list)
    #: One row per configured repo: outcome, ``scanned_at`` and reason when unreadable (#4779).
    scan_ledger: list[dict[str, Any]] = field(default_factory=list)
    escalations: list[dict[str, Any]] = field(default_factory=list)
    completed_scans: dict[str, str] = field(default_factory=dict)
    #: Per-head eligibility and merge_group start events (#4853). Enqueue acks are added by the CLI.
    admission: list[dict[str, Any]] = field(default_factory=list)
    #: One joined receipt per queue removal seen this pass, collected before planning (#5271).
    removal_receipts: list[dict[str, Any]] = field(default_factory=list)
    #: Age of the oldest queued PR across the fleet, and the hub hold-read result (#5079).
    oldest_queued_pr_age_minutes: float | None = None
    hold_read: dict[str, Any] | None = None
    #: True when the pass stopped early at its wall-clock budget (#5204).
    partial: bool = False
    status: str | None = None
    #: Recorded guard verdicts for this pass, each a :func:`guard_record` mapping (#5205).
    guards: list[dict[str, Any]] = field(default_factory=list)


def default_skip_path(repo_root: Path) -> Path:
    return repo_root / "config" / "merge_shepherd_skip.json"


def resolve_merge_shepherd_review_store(*, repo_root: Path) -> object | None:
    """Open the staff run store at the same path the hub ``RunStore`` uses."""
    from staff.store import RunStore, default_db_path

    _ = repo_root  # skip list and arming still key off the checkout; reviews live in config dir
    path = default_db_path()
    if not path.is_file():
        return None
    return RunStore(path=path)


def load_skip_list(path: Path) -> frozenset[tuple[str, int]]:
    if not path.is_file():
        return frozenset()
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("skip_prs") if isinstance(raw, dict) else raw
    out: set[tuple[str, int]] = set()
    for row in items or []:
        if not isinstance(row, Mapping):
            continue
        repo = str(row.get("repo") or "").strip()
        num = row.get("number")
        if repo and isinstance(num, int) and num > 0:
            out.add((repo, num))
    return frozenset(out)


def _repo_arm_cap(repo: str) -> int:
    return ARM_CAP_RD if repo == RD_REPO else ARM_CAP_DEFAULT


def _commit_nodes(node: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = (node.get("commits") or {}).get("nodes") or []
    commits: list[Mapping[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        commit = item.get("commit")
        if isinstance(commit, Mapping):
            commits.append(commit)
    return commits


_COMMIT_MODEL_TRAILER = re.compile(r"^(?:Model|Agent-Id):\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_COMMIT_CO_AUTHOR = re.compile(r"^Co-Authored-By:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


def _commit_author_login(commit: Mapping[str, Any]) -> str:
    """GitHub login of a commit's ``GitActor`` author: ``user.login``, legacy ``login``."""
    author = commit.get("author")
    if not isinstance(author, Mapping):
        return ""
    user = author.get("user")
    if isinstance(user, Mapping) and str(user.get("login") or "").strip():
        return str(user["login"]).strip()
    return str(author.get("login") or "").strip()


def pr_contributors_from_node(node: Mapping[str, Any]) -> tuple[dict[str, str], ...] | None:
    """Commit contributors (GitHub login + declared models) from a snapshot node (#5657).

    Post: ``None`` only when the node carries no attribution data at all (no
    commits connection, or commit rows naming none of the selected attribution
    fields — legacy fixtures, so callers keep the opener-login rule); ``()``
    when the commits connection is truncated (``hasPreviousPage``), so no
    approve can be proven independent of an unseen contributor — a PR with more
    than the requested 20 commits therefore fails closed here until the history
    is paginated. Otherwise one ``{"login", "model"}`` entry per distinct
    (author, declared model) pair: *every* ``Model:``/``Agent-Id:`` trailer and
    every ``Co-Authored-By:`` identity on a commit contributes, and a commit
    whose attribution fields are present but name neither login nor model is
    kept as an empty entry so the independence check fails closed on it
    (#5657 review). The live snapshot always selects those fields, so a real
    unattributable commit — null author, empty body — is present-but-empty,
    never absent.
    """
    if not isinstance(node, Mapping):
        return None
    connection = node.get("commits")
    if not isinstance(connection, Mapping):
        return None
    page_info = connection.get("pageInfo")
    if isinstance(page_info, Mapping) and page_info.get("hasPreviousPage") is True:
        return ()
    raw = connection.get("nodes")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or not raw:
        return None
    entries: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(login: str, model: str) -> None:
        if (login, model) not in seen:
            seen.add((login, model))
            entries.append({"login": login, "model": model})

    for item in raw:
        commit = item.get("commit") if isinstance(item, Mapping) else None
        if not isinstance(commit, Mapping):
            _add("", "")
            continue
        if not any(field in commit for field in ("author", "messageHeadline", "messageBody", "message")):
            continue  # Absent attribution data (legacy fixture row), not an empty attribution.
        message = "\n".join(str(commit.get(field) or "") for field in ("messageHeadline", "messageBody", "message"))
        models = [m.strip() for m in _COMMIT_MODEL_TRAILER.findall(message) if m.strip()]
        co_authors = [c.strip() for c in _COMMIT_CO_AUTHOR.findall(message) if c.strip()]
        login = _commit_author_login(commit)
        for model in models or [""]:
            _add(login, model)
        for co_author in co_authors:
            _add("", co_author)
    return tuple(entries) if entries else None


def _head_commit(node: Mapping[str, Any]) -> Mapping[str, Any]:
    """The head commit. Prefer ``headRefOid``; otherwise the last node.

    ``commits(last: N)`` is chronological, so the last node is the newest head
    when the oid is absent (older fixtures).
    """
    commits = _commit_nodes(node)
    if not commits:
        return {}
    head = head_sha_or_empty(node.get("headRefOid"))
    if head:
        for commit in commits:
            if head_sha_or_empty(commit.get("oid")) == head:
                return commit
    return commits[-1]


def _checks_state(node: Mapping[str, Any]) -> str:
    commit = _head_commit(node)
    rollup = commit.get("statusCheckRollup") if commit else {}
    return str((rollup or {}).get("state") or "UNKNOWN").upper()


def ci_failures_from_commits(node: Mapping[str, Any], *, pr: int) -> tuple[HeadCheckFailure, ...]:
    """CI-failed heads in ``node``. A commit without an oid or time is not evidence."""
    if pr <= 0:
        raise ValueError("pr must be > 0")
    failures: list[HeadCheckFailure] = []
    for commit in _commit_nodes(node):
        state = str((commit.get("statusCheckRollup") or {}).get("state") or "").upper()
        if state not in {"FAILURE", "ERROR"}:
            continue
        sha = head_sha_or_empty(commit.get("oid"))
        recorded = str(commit.get("committedDate") or "").strip()
        if not sha or not recorded:
            continue
        failures.append(HeadCheckFailure(pr=pr, head_sha=sha, recorded_at=recorded, state=state))
    return tuple(failures)


def _label_names(node: Mapping[str, Any]) -> tuple[str, ...]:
    labels = (node.get("labels") or {}).get("nodes") or []
    return tuple(str(n.get("name") or "") for n in labels if isinstance(n, Mapping) and n.get("name"))


def label_blocks_shepherd(node: Mapping[str, Any]) -> str:
    for name in _label_names(node):
        normalized = normalize_hold_label(name)
        if normalized in SHEPHERD_HOLD_LABELS:
            return f"label_{normalized.replace('-', '_')}"
    return ""


class HoldFetchTimeout(OSError):
    """A holds read the caller stopped waiting for (#5205).

    The worker was abandoned, not cancelled: it can still answer after this is raised.
    :attr:`arrived_late` says whether it did, and :meth:`late_result` discards such an
    answer — a late response never turns a timeout into a successful read, and the
    recorded status stays ``timeout`` so a consumer can tell it from a cancellation.
    """

    def __init__(self, timeout_sec: float, done: threading.Event, outcome: dict[str, Any]) -> None:
        super().__init__(f"timeout:{timeout_sec:g}s")
        self.timeout_sec = timeout_sec
        self._done = done
        self._outcome = outcome

    @property
    def arrived_late(self) -> bool:
        """True once the abandoned worker has finished after the timeout."""
        return self._done.is_set()

    def late_result(self) -> list[dict[str, Any]] | None:
        """The late answer, when one arrived; always discarded by the caller."""
        if not self._done.is_set():
            return None
        holds = self._outcome.get("holds")
        return list(holds) if isinstance(holds, list) else None


class HoldRowSchemaError(OSError):
    """A hold row whose fields cannot be interpreted (#5205).

    Raised at the read boundary instead of letting a malformed row flow on: a row the
    reader does not understand must fail the read, not silently match nothing.
    """


def received_shape(value: Any, *, limit: int = 200) -> str:
    """A bounded structural citation of what a reader received, for the receipt (#5205).

    Post: names the container type and its size - never a key or value carried by the
    body - so an unavailable read stays citable without echoing response content into
    a published receipt. At most ``limit`` characters.
    """
    if isinstance(value, Mapping):
        text = f"object(fields={len(value)})"
    elif isinstance(value, (list, tuple)):
        text = f"list(len={len(value)})"
    elif isinstance(value, (bytes, bytearray)):
        text = f"bytes(len={len(value)})"
    elif isinstance(value, str):
        text = f"str(len={len(value)})"
    else:
        text = type(value).__name__
    return text if len(text) <= limit else text[: limit - 3] + "..."


def holds_envelope_citation(body: Any, *, limit: int = 200) -> str:
    """A bounded citation of a holds envelope built only from trusted field presence.

    Post: for a mapping, its field count plus whether each field of the v1 contract
    (``holds``, ``path``) is present and of the expected type - never a key the body
    happened to carry and never a value. Anything else delegates to
    :func:`received_shape`. At most ``limit`` characters.
    """
    if not isinstance(body, Mapping):
        return received_shape(body, limit=limit)
    holds = "absent" if "holds" not in body else ("list" if isinstance(body["holds"], list) else "not_list")
    path = "absent" if "path" not in body else ("str" if isinstance(body["path"], str) else "not_str")
    text = f"object(fields={len(body)}, holds={holds}, path={path})"
    return text if len(text) <= limit else text[: limit - 3] + "..."


class HoldsEnvelopeError(OSError):
    """A hub holds response that is not a complete envelope (#5205).

    The bounded structural citation of what was received rides on the error, so the
    guard record that normalises the fault can keep it: an unavailable read must still
    be citable, and a truncated or unrecognised body must never read as "no holds".
    ``retryable`` is True only for a body that was cut short mid-read - a transport
    fault a second attempt can cure - never for a complete body of the wrong shape.
    """

    def __init__(self, problem: str, received: Any, *, retryable: bool = False) -> None:
        super().__init__(f"unparseable:{problem}")
        self.problem = problem
        self.received = holds_envelope_citation(received)
        self.retryable = retryable


def holds_envelope_problem(body: Any) -> str:
    """Why ``body`` is not a complete hub holds response, or ``""`` when it is.

    The v1 contract (``backend/staff/models.py`` ``StaffHoldsResponse``) is a JSON
    object carrying an explicit ``holds`` list and, when present, a string ``path``.
    An absent key is not an empty list: an incomplete or unrecognised body is
    unavailable, never a verified empty hold set.
    """
    if not isinstance(body, Mapping):
        return "holds_envelope_not_object"
    if "holds" not in body:
        return "holds_envelope_missing_holds"
    if not isinstance(body["holds"], list):
        return "holds_envelope_holds_not_list"
    if "path" in body and not isinstance(body["path"], str):
        return "holds_envelope_path"
    return ""


#: Leading codes a transport ``OSError`` may already carry: a fixed token or an
#: integer HTTP status, so keeping one cannot echo caller data (#5205).
_BOUNDED_TRANSPORT_CODES = frozenset({"unreachable", "incomplete_read", "invalid_url"})


def transport_reason(exc: BaseException) -> str:
    """A bounded, typed reason for a hold-read failure, never the exception's raw text.

    Post: the reader's own errors keep the structured reason they already carry
    (``timeout:<sec>s``, ``unparseable:<problem>``, a hold-row schema code); any other
    ``OSError`` becomes a fixed transport code. urllib embeds the request URL - and so
    any credential or query string in it - in its message, so raw text is never kept.
    """
    if isinstance(exc, HoldFetchTimeout):
        return f"{HOLD_READ_TIMEOUT}:{exc.timeout_sec:g}s"
    if isinstance(exc, HoldsEnvelopeError):
        return f"{HOLD_READ_UNPARSEABLE}:{exc.problem}"
    if isinstance(exc, HoldRowSchemaError):
        # Already bounded: a fixed problem vocabulary plus an integer row index.
        return str(exc)
    code = str(exc).partition(":")[0]
    if code in _BOUNDED_TRANSPORT_CODES or (code.startswith("http_") and code[5:].isdigit()):
        return code
    return HOLD_READ_UNREACHABLE


def hold_scope_problem(entry: str) -> str:
    """Why ``entry`` is not a canonical hub ``applies_to`` scope, or ``""`` when it is.

    The hub vocabulary (``backend/staff/holds.py``) is a role name, ``*`` or
    ``repo:<name>``. A prefixed scope outside it (``repo:`` with no name, ``env:prod``)
    would match nothing while still reading as a successful lookup, so it is refused
    as a schema fault instead.
    """
    if entry == HOLD_SCOPE_ALL:
        return ""
    if entry.startswith(HOLD_SCOPE_REPO_PREFIX):
        repo_name = entry[len(HOLD_SCOPE_REPO_PREFIX) :]
        return "" if _HOLD_SCOPE_NAME_RE.match(repo_name) else "hold_row_scope_repo"
    if ":" in entry:
        return "hold_row_scope_unsupported"
    return "" if _HOLD_SCOPE_NAME_RE.match(entry) else "hold_row_scope"


def hold_row_problem(row: Any) -> str:
    """Return why ``row`` is not an actionable hold row, or ``""`` when it is.

    Post: ``""`` exactly when ``row`` is a mapping with a non-empty string ``text``,
    an explicitly present non-empty ``applies_to`` of canonical scopes, ``active`` a
    bool (when present) and ``kind`` a string in :data:`HOLD_KINDS`. An absent field
    is not an empty one: the hub always serialises ``applies_to`` and ``kind``, so a
    row without them is unreadable, never "applies to nothing".
    """
    if not isinstance(row, Mapping):
        return "hold_row_not_object"
    text = row.get("text")
    if not isinstance(text, str) or not text.strip():
        return "hold_row_text"
    if "applies_to" not in row:
        return "hold_row_applies_to_absent"
    applies_to = row.get("applies_to")
    if not isinstance(applies_to, list) or not applies_to:
        return "hold_row_applies_to"
    for entry in applies_to:
        if not isinstance(entry, str) or not entry.strip():
            return "hold_row_applies_to"
        problem = hold_scope_problem(entry.strip())
        if problem:
            return problem
    active = row.get("active")
    if active is not None and not isinstance(active, bool):
        return "hold_row_active"
    kind = row.get("kind")
    # Type before membership: a list kind is unhashable and would escape the set
    # test as a raw TypeError instead of a structured schema reason (#5205).
    if not isinstance(kind, str) or kind not in HOLD_KINDS:
        return "hold_row_kind"
    return ""


def validate_hold_rows(rows: Sequence[Any]) -> list[dict[str, Any]]:
    """Every row interpretable, or :class:`HoldRowSchemaError` naming the first bad one.

    Used at each boundary a hold set enters through (the hub body, the snapshot file,
    an injected fetcher), so no consumer ever sees a row it would read as nonmatching.
    """
    validated: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise HoldRowSchemaError("unparseable:hold_row_not_object")
        problem = hold_row_problem(row)
        if problem:
            raise HoldRowSchemaError(f"unparseable:hold_row_schema:{problem}:index={index}")
        validated.append(dict(row))
    return validated


class HoldReadRateLimiter:
    """Refuse a duplicate transport read of the same endpoint inside one window (#5205).

    A pass polls one hub endpoint, and a repeated poll of the same data must reuse the
    first answer instead of paying for a second read: the retry loop inside
    :func:`resolve_hub_holds_policy` already bounds one read, so this bounds *repeats*.
    The window is the wall budget of one read, i.e. the longest a single read may take,
    which makes the reuse interval as long as the read it replaces.
    """

    def __init__(
        self,
        *,
        window_sec: float = HOLDS_FETCH_WALL_BUDGET_SEC,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_sec = window_sec
        self._monotonic = monotonic
        self._last: dict[str, tuple[float, list[dict[str, Any]], str | None]] = {}

    def cached(self, key: str) -> tuple[list[dict[str, Any]], str | None] | None:
        """The first read's result while it is still inside the window, else ``None``."""
        entry = self._last.get(key)
        if entry is None:
            return None
        recorded_at, holds, error = entry
        if self._monotonic() - recorded_at >= self.window_sec:
            return None
        return [dict(row) for row in holds], error

    def record(self, key: str, holds: Sequence[Mapping[str, Any]], error: str | None) -> None:
        self._last[key] = (self._monotonic(), [dict(row) for row in holds], error)

    def clear(self) -> None:
        self._last.clear()


def _call_with_timeout(
    fetch_holds: Callable[[str, str], list[dict[str, Any]]],
    url: str,
    token: str,
    timeout_sec: float | None,
) -> list[dict[str, Any]]:
    """Run ``fetch_holds`` and wait at most ``timeout_sec`` for it (#5204).

    Contract: the timeout bounds *the caller's wait*, not the worker. A Python thread
    blocked in I/O cannot be killed, so a timed-out attempt is abandoned, never
    cancelled: the thread keeps running and a late answer observed before the read
    ends is reported as :data:`HOLD_TRANSPORT_LATE_IGNORED` through
    :class:`HoldFetchTimeout`, then discarded; one arriving after the last check is
    discarded unrecorded. The worker is a daemon, so a stuck read can never keep the
    interpreter alive at exit, and the production fetcher also sets its own urllib
    socket timeout (:data:`HOLDS_FETCH_TIMEOUT_SEC`) as the real transport bound.
    Callers must treat a timeout as a failed read, never as an empty hold list.
    """
    if timeout_sec is None or timeout_sec <= 0:
        return fetch_holds(url, token)
    outcome: dict[str, Any] = {}
    done = threading.Event()

    def _worker() -> None:
        try:
            outcome["holds"] = fetch_holds(url, token)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            outcome["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_worker, name="holds-fetch", daemon=True)
    worker.start()
    if not done.wait(timeout_sec):
        raise HoldFetchTimeout(timeout_sec, done, outcome)
    error = outcome.get("error")
    if isinstance(error, BaseException):
        raise error
    return outcome["holds"]


def _save_holds_snapshot(path: Path | None, holds: Sequence[Mapping[str, Any]], *, moment: datetime) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_suffix(".tmp")
        pending.write_text(
            json.dumps(
                {
                    "version": HOLDS_SNAPSHOT_VERSION,
                    "fetched_at": utc_stamp(moment),
                    "holds": [dict(row) for row in holds],
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        pending.replace(path)
    except OSError as exc:
        log.warning("Merge shepherd could not save holds snapshot %s: %s", path, exc)


def _load_fresh_holds_snapshot(
    path: Path | None,
    *,
    max_age_minutes: float,
    moment: datetime,
) -> list[dict[str, Any]] | None:
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(raw, Mapping) or raw.get("version") != HOLDS_SNAPSHOT_VERSION:
        return None
    fetched_at = _as_utc(str(raw.get("fetched_at") or ""))
    holds = raw.get("holds")
    if fetched_at is None or not isinstance(holds, list):
        return None
    now_utc = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    age_seconds = (now_utc - fetched_at).total_seconds()
    # A future-dated stamp is not evidence of freshness, and the boundary is stale:
    # only a snapshot strictly younger than the limit may stand in for a live read.
    if age_seconds < 0 or age_seconds >= max_age_minutes * 60.0:
        return None
    try:
        return validate_hold_rows(holds)
    except HoldRowSchemaError as exc:
        # An unreadable record is not a cached hold set: fall back to failing closed.
        log.warning("Merge shepherd ignored holds snapshot %s: %s", path, exc)
        return None


def _record_late_response(
    guards: list[dict[str, Any]] | None,
    pending: HoldFetchTimeout | None,
) -> bool:
    """Record an abandoned worker's late answer, when it is observed at this check (#5205).

    Post: True when the answer had already arrived and was recorded, so the caller drops
    it. A worker still running is not recorded: it cannot be joined, so an answer that
    arrives after the last check is discarded unrecorded. The read stays a timeout: a
    late answer is neither a success nor a cancellation.
    """
    if pending is None or not pending.arrived_late:
        return False
    if guards is not None:
        guards.append(
            guard_record(
                "holds_read",
                HOLD_TRANSPORT_LATE_IGNORED,
                detail=str(pending),
                holds=len(pending.late_result() or ()),
            )
        )
    return True


def resolve_hub_holds_policy(
    *,
    mode: str,
    dashboard_url: str,
    token: str,
    fetch_holds: Callable[[str, str], list[dict[str, Any]]] | None = None,
    snapshot_path: Path | None = None,
    snapshot_max_age_minutes: float = HOLDS_SNAPSHOT_MAX_AGE_MINUTES,
    max_attempts: int = HOLDS_FETCH_ATTEMPTS,
    backoff_sec: Sequence[float] = HOLDS_FETCH_BACKOFF_SEC,
    timeout_sec: float | None = HOLDS_FETCH_TIMEOUT_SEC,
    wall_budget_sec: float | None = HOLDS_FETCH_WALL_BUDGET_SEC,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _utc_now,
    guards: list[dict[str, Any]] | None = None,
    duplicate_guard: HoldReadRateLimiter | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Hub schedule holds are required in production; retry then fall back to fresh snapshot or fail closed.

    ``mode`` is one of :data:`HUB_HOLDS_MODES`: ``required`` fails closed, ``tolerant``
    continues without holds, and the disabled aliases prove the read switched off. Any
    other value is refused as unavailable before the hub is read, so a typo can never
    silently take the tolerant path (#5205).

    ``guards`` is an optional sink: every transport verdict (``ok``, ``timeout``,
    ``late_response_ignored``, ``unreachable``, ``unparseable``,
    ``duplicate_read_suppressed``) is appended to it, so the payload records *why* a
    read failed in a vocabulary a consumer can assert on rather than prose to parse
    (#5205). Every call appends exactly one terminal verdict (``ok``, ``snapshot`` or
    ``holds_unavailable``): the attempts on the way to it are kept, never dropped.
    ``duplicate_guard`` reuses a read of the same endpoint made inside its window; the
    reused read's terminal verdict belongs to the call that made it, so a caller
    passing a ``duplicate_guard`` must pass the same ``guards`` sink as that call.
    """
    normalized = mode.strip().lower()
    if normalized not in HUB_HOLDS_MODES:
        # A fixed code, never the caller's spelling: the mode string is configuration
        # input and may itself be a secret pasted into the wrong variable (#5205).
        detail = "unknown_mode"
        if guards is not None:
            guards.append(guard_record("holds_read", HOLDS_UNAVAILABLE_PREFIX, detail=detail))
        return [], f"{HOLDS_UNAVAILABLE_PREFIX}:{detail}"
    if normalized in HUB_HOLDS_MODES_DISABLED:
        if guards is not None:
            # Its own terminal, not ``ok``: a proven-disabled read is a third state,
            # not a successful hold set (#5205).
            guards.append(guard_record("holds_read", HOLD_READ_DISABLED, detail="holds disabled"))
        return [], None
    url = dashboard_url.strip().rstrip("/")
    auth = token.strip()
    if not url or not auth:
        if normalized == "required":
            if guards is not None:
                guards.append(guard_record("holds_read", HOLDS_UNAVAILABLE_PREFIX, detail="not_configured"))
            return [], f"{HOLDS_UNAVAILABLE_PREFIX}:not_configured"
        if guards is not None:
            guards.append(guard_record("holds_read", HOLDS_UNAVAILABLE_PREFIX, detail="not_configured", required=False))
        return [], None
    if fetch_holds is None:
        if guards is not None:
            guards.append(guard_record("holds_read", HOLDS_UNAVAILABLE_PREFIX, detail="fetcher_missing"))
        return [], f"{HOLDS_UNAVAILABLE_PREFIX}:fetcher_missing"
    if duplicate_guard is not None:
        reused = duplicate_guard.cached(url)
        if reused is not None:
            prior_holds, prior_error = reused
            if guards is not None:
                guards.append(
                    guard_record(
                        "holds_read",
                        HOLDS_DUPLICATE_READ,
                        detail="reused the read made inside this pass",
                        error=prior_error or "",
                    )
                )
            return prior_holds, prior_error
    attempts = max(1, int(max_attempts))
    deadline = monotonic() + wall_budget_sec if wall_budget_sec is not None and wall_budget_sec > 0 else None
    last_exc: OSError | None = None
    pending_timeout: HoldFetchTimeout | None = None
    for attempt in range(attempts):
        remaining = None if deadline is None else deadline - monotonic()
        if remaining is not None and remaining <= 0:
            break
        attempt_timeout = timeout_sec
        if remaining is not None and (attempt_timeout is None or attempt_timeout > remaining):
            attempt_timeout = remaining
        try:
            holds = validate_hold_rows(_call_with_timeout(fetch_holds, url, auth, attempt_timeout))
        except OSError as exc:
            last_exc = exc
            timeout_exc: HoldFetchTimeout | None = exc if isinstance(exc, HoldFetchTimeout) else None
            if timeout_exc is not None:
                pending_timeout = timeout_exc
            record_exc = isinstance(exc, HoldRowSchemaError) or (
                isinstance(exc, HoldsEnvelopeError) and not exc.retryable
            )
            if record_exc:
                verdict = HOLD_READ_UNPARSEABLE
            elif timeout_exc is not None:
                verdict = HOLD_READ_TIMEOUT
            else:
                verdict = HOLD_READ_UNREACHABLE
            if guards is not None:
                # A typed reason, never the exception's text: a transport message can
                # carry the request URL and its credentials (#5205).
                record = guard_record("holds_read", verdict, detail=transport_reason(exc), attempt=attempt + 1)
                # An envelope fault is normalised to a bounded reason, but what was
                # received stays citable on the record (#5205).
                received = getattr(exc, "received", "")
                if received:
                    record["received"] = received
                guards.append(record)
            if record_exc:
                # The record, not the transport, is the problem: a retry reads the
                # same uninterpretable answer again.
                break
            if attempt + 1 < attempts:
                delay = backoff_sec[min(attempt, len(backoff_sec) - 1)] if backoff_sec else 0.0
                if deadline is not None:
                    delay = min(delay, max(0.0, deadline - monotonic()))
                if delay > 0:
                    sleep(delay)
                if timeout_exc is not None and _record_late_response(guards, pending_timeout):
                    pending_timeout = None
        else:
            if guards is not None:
                # The row count says the response was non-empty even when no hold
                # matches a PR, so a match-less answer never looks like "no holds".
                schedule_holds = sum(
                    1 for row in holds if row.get("active", True) and str(row.get("kind") or "") == "schedule"
                )
                guards.append(guard_record("holds_read", HOLD_READ_OK, holds=len(holds), schedule_holds=schedule_holds))
            _save_holds_snapshot(snapshot_path, holds, moment=now())
            result: tuple[list[dict[str, Any]], str | None] = (holds, None)
            if duplicate_guard is not None:
                duplicate_guard.record(url, holds, None)
            return result
    if pending_timeout is not None and _record_late_response(guards, pending_timeout):
        pending_timeout = None
    failure = transport_reason(last_exc) if last_exc is not None else "wall_budget_exhausted"
    if normalized == "required":
        cached = _load_fresh_holds_snapshot(
            snapshot_path,
            max_age_minutes=snapshot_max_age_minutes,
            moment=now(),
        )
        if cached is not None:
            if guards is not None:
                guards.append(guard_record("holds_read", HOLD_READ_SNAPSHOT, detail=failure, holds=len(cached)))
            result = (cached, f"{HOLDS_STALE_STATUS}:{failure}")
        else:
            if guards is not None:
                guards.append(guard_record("holds_read", HOLDS_UNAVAILABLE_PREFIX, detail=failure))
            result = ([], f"{HOLDS_UNAVAILABLE_PREFIX}:unreachable:{failure}")
        if duplicate_guard is not None:
            duplicate_guard.record(url, result[0], result[1])
        return result
    if guards is not None:
        guards.append(guard_record("holds_read", HOLDS_UNAVAILABLE_PREFIX, detail=failure, required=False))
    if duplicate_guard is not None:
        duplicate_guard.record(url, [], None)
    return [], None


def resolve_live_arming(
    *,
    merge_shepherd_live: str,
    input_dry_run: str,
    cli_dry_run: bool,
    github_event_name: str = "",
) -> bool:
    """Scheduled runs ignore workflow_dispatch dry_run defaults so MERGE_SHEPHERD_LIVE can arm."""
    if cli_dry_run:
        return False
    dry_input = input_dry_run
    if github_event_name and github_event_name != "workflow_dispatch":
        dry_input = ""
    if dry_input.strip().lower() in {"true", "1", "yes"}:
        return False
    return merge_shepherd_live.strip().lower() == "true"


def hold_read_transport(reason: str | None) -> str:
    """The transport verdict behind a hold-read reason: ``timeout``, ``unparseable``, ``unreachable`` or ``ok``.

    A read the caller stopped waiting for is a :data:`HOLD_READ_TIMEOUT`. The worker was
    abandoned, not cancelled, so no read is ever reported as cancelled (#5205). A row
    the reader could not interpret is :data:`HOLD_READ_UNPARSEABLE`: it is a failed
    read, not an empty hold list.
    """
    text = (reason or "").strip().lower()
    if not text:
        return HOLD_READ_OK
    if HOLD_READ_TIMEOUT in text:
        return HOLD_READ_TIMEOUT
    if HOLD_READ_UNPARSEABLE in text:
        return HOLD_READ_UNPARSEABLE
    return HOLD_READ_UNREACHABLE


def holds_receipt_contract(guards: Sequence[Mapping[str, Any]], *, reason: str) -> None:
    """Enforce the receipt shape of a failed hold read (#5205).

    Pre: ``guards`` is the guard stream of one pass and ``reason`` its hold-read
    failure. Post: returns only when the stream carries every attempt and exactly one
    terminal ``holds_read`` verdict, and that verdict agrees with ``reason`` (a fresh
    snapshot for a ``holds_stale`` reason, an unavailable read otherwise). Raises
    ``ValueError`` otherwise, so a receipt missing its attempts or its terminal state
    is rejected at assembly instead of being published.
    """
    terminals = [
        record
        for record in guards
        if record.get("guard") == "holds_read" and record.get("status") in HOLD_READ_TERMINAL_STATUSES
    ]
    if len(terminals) != 1:
        raise ValueError(f"holds receipt must carry exactly one terminal holds_read verdict, got {len(terminals)}")
    expected = HOLD_READ_SNAPSHOT if reason.startswith(f"{HOLDS_STALE_STATUS}:") else HOLDS_UNAVAILABLE_PREFIX
    actual = str(terminals[0].get("status") or "")
    if actual != expected:
        raise ValueError(f"holds receipt verdict {actual!r} disagrees with reason {reason!r}")


def holds_gate_failed_payload(
    *,
    live: bool,
    reason: str,
    guards: Sequence[Mapping[str, Any]],
    last_complete_passes: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The payload for a failed hold read, built from the read's own guard stream.

    Pre: ``guards`` is the stream :func:`resolve_hub_holds_policy` appended to for this
    pass and satisfies :func:`holds_receipt_contract` for ``reason``. Post: the payload
    carries that stream unchanged plus the pass's single ``actions`` record, so the
    attempts are preserved and there is exactly one terminal state per pass.
    """
    holds_receipt_contract(guards, reason=reason)
    moment = now or _utc_now()
    stamp = utc_stamp(moment)
    is_stale = reason.startswith(f"{HOLDS_STALE_STATUS}:")
    summary = PassSummary(
        errors=[reason],
        scan_ledger=[scan_row(repo, SCAN_FETCH_ERROR, stamp, reason) for repo in SHEPHERD_REPOS],
    )
    payload = summary_to_json(
        summary,
        last_complete_passes=last_complete_passes,
        now=moment,
        hold_read=hold_read_snapshot(reason, checked_at=stamp, state=holds_read_state(guards)),
    )
    payload["live"] = live
    payload["armed"] = []
    payload["executed"] = []
    payload["executed_disarms"] = []
    payload["holds_unavailable"] = reason
    payload["status"] = HOLDS_STALE_STATUS if is_stale else HOLDS_UNAVAILABLE_PREFIX
    payload["guards"] = [dict(record) for record in guards]
    payload["guards"].append(
        guard_record("actions", "zero", armed=0, disarmed=0, executed=0, detail="no work was started")
    )
    if is_stale:
        payload["holds_stale"] = reason
    return payload


def guard_record(name: str, status: str, *, detail: str = "", **fields: Any) -> dict[str, Any]:
    """One recorded guard decision, for health consumers reading the pass payload (#5205).

    Pre: ``name`` is the guard, ``status`` its verdict, both from the vocabularies above.
    Post: a plain mapping a consumer can assert on without parsing prose, and without
    mistaking "nothing to do" for "could not decide".
    """
    record: dict[str, Any] = {"guard": name, "status": status}
    if detail:
        record["detail"] = detail
    for key, value in fields.items():
        record[key] = value
    return record


@dataclass(frozen=True)
class RunAgeVerdict:
    """Whether this run may start work, from its creation stamp (#5205).

    Post: ``eligible`` is True only for a clock that was read, is not future-dated and
    is strictly younger than the limit. The boundary value itself is *not* eligible,
    matching the holds-snapshot rule in :func:`_load_fresh_holds_snapshot`, so the two
    fail-closed clocks of one pass cannot disagree about which side of a limit is safe.
    """

    status: str
    age_minutes: float | None
    max_age_minutes: float
    at_boundary: bool = False
    reason: str = ""

    @property
    def eligible(self) -> bool:
        return self.status == RUN_AGE_ELIGIBLE

    def to_guard(self) -> dict[str, Any]:
        return guard_record(
            "run_age_clock",
            self.status,
            detail=self.reason,
            age_minutes=None if self.age_minutes is None else round(self.age_minutes, 2),
            max_age_minutes=self.max_age_minutes,
            at_boundary=self.at_boundary,
        )


def judge_run_age_clock(
    *,
    enqueued_at: str | datetime | None,
    now: datetime | None = None,
    max_age_minutes: float = RUN_AGE_MAX_MINUTES,
) -> RunAgeVerdict:
    """Judge run age against ``max_age_minutes`` and return the eligibility verdict.

    The age is measured from the run's creation stamp when this executes, which is
    after the workflow's checkout/setup/install steps: it therefore bounds queue wait
    from above (it also counts setup and execution) rather than measuring it exactly.
    A stamp in the future is nonsensical — a clock we cannot trust is not a young run —
    so it is a verdict of its own rather than a clamped zero.
    """
    # Design by Contract: a nonsensical bound must fail closed (raise), never
    # silently judge. NaN compares False against every bound (fail-open
    # eligible) and inf disables the guard, so both are refused here (#5367).
    if isinstance(max_age_minutes, bool) or not isinstance(max_age_minutes, int | float):
        raise TypeError(f"max_age_minutes must be a number, got {type(max_age_minutes).__name__}: {max_age_minutes!r}")
    if not math.isfinite(max_age_minutes) or not 0 <= max_age_minutes <= RUN_AGE_MAX_MINUTES_LIMIT:
        raise ValueError(
            f"max_age_minutes must be finite and within [0, {RUN_AGE_MAX_MINUTES_LIMIT:.0f}], got {max_age_minutes}"
        )
    if enqueued_at is None:
        return RunAgeVerdict(RUN_AGE_CLOCK_UNKNOWN, None, max_age_minutes, reason="no_stamp")
    queued: datetime | None
    if isinstance(enqueued_at, datetime):
        queued = enqueued_at if enqueued_at.tzinfo else enqueued_at.replace(tzinfo=UTC)
    else:
        queued = _as_utc(str(enqueued_at))
    if queued is None:
        return RunAgeVerdict(RUN_AGE_CLOCK_UNKNOWN, None, max_age_minutes, reason="unparseable_stamp")
    moment = now or _utc_now()
    now_utc = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    age_minutes = (now_utc - queued).total_seconds() / 60.0
    if age_minutes < 0:
        return RunAgeVerdict(
            RUN_AGE_CLOCK_FUTURE,
            None,
            max_age_minutes,
            reason=f"stamp_ahead_of_clock:{abs(age_minutes):.1f}m",
        )
    if age_minutes >= max_age_minutes:
        return RunAgeVerdict(
            QUEUE_STALE_STATUS,
            age_minutes,
            max_age_minutes,
            at_boundary=math.isclose(age_minutes, max_age_minutes, abs_tol=1e-9),
            reason=f"{age_minutes:.1f}m>={max_age_minutes:.1f}m",
        )
    return RunAgeVerdict(RUN_AGE_ELIGIBLE, age_minutes, max_age_minutes)


def run_age_blocked_payload(
    *,
    live: bool,
    verdict: RunAgeVerdict,
    source: str = "unknown",
    unknown_reason: str = "",
    last_complete_passes: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the early exit for a run that is *not eligible* to start work (#5204/#5205).

    Pre: ``verdict.eligible`` is False. Post: the payload's ``status`` is the verdict's
    own status — ``queue_stale`` for a measured over-age clock, ``clock_unknown`` or
    ``clock_future`` for a clock that could not be trusted — so a health consumer can
    tell a stale queue from an unreadable clock instead of reading one generic result
    that looks like a successful pass.
    """
    if verdict.eligible:
        raise ValueError("run_age_blocked_payload requires a verdict that is not eligible")
    moment = now or _utc_now()
    stamp = utc_stamp(moment)
    reason = f"{verdict.status}:{verdict.reason}" if verdict.reason else verdict.status
    summary = PassSummary(
        errors=[reason],
        scan_ledger=[scan_row(repo, SCAN_FETCH_ERROR, stamp, reason) for repo in SHEPHERD_REPOS],
    )
    payload = summary_to_json(
        summary,
        last_complete_passes=last_complete_passes,
        now=moment,
        hold_read=hold_read_snapshot(f"{HOLDS_UNAVAILABLE_PREFIX}:skipped_run_age_blocked", checked_at=stamp),
    )
    payload["live"] = live
    payload["armed"] = []
    payload["executed"] = []
    payload["executed_disarms"] = []
    payload["status"] = verdict.status
    payload["guards"] = [
        verdict.to_guard(),
        guard_record("actions", "zero", armed=0, disarmed=0, executed=0, detail="no work was started"),
    ]
    payload["run_age"] = {
        "status": verdict.status,
        "eligible": False,
        "minutes": None if verdict.age_minutes is None else round(verdict.age_minutes, 2),
        "threshold_minutes": verdict.max_age_minutes,
        "at_boundary": verdict.at_boundary,
        "source": source,
        "unknown_reason": unknown_reason,
        # The age is measured after setup, so it is an upper bound on queue wait, never
        # a claim that the run waited exactly this long — and an unmeasured clock
        # claims no bound at all.
        "queue_wait_is_upper_bound": verdict.age_minutes is not None,
    }
    return payload


def _access_denial_lines(message: str) -> list[str]:
    return [line.strip().removeprefix("gh: ") for line in message.splitlines() if line.strip()]


def is_repo_access_error(message: str) -> bool:
    """Return True only when a fetch failure is purely "this token cannot read this repo".

    Contract: every non-empty line of ``message`` (``gh`` prints one per denied node)
    must be an access denial. An empty message, or a denial mixed with any other
    error (auth, rate limit, server, malformed payload), is not an access error.
    """
    lines = _access_denial_lines(message)
    return bool(lines) and all(line == _REPO_ACCESS_DENIED or _REPO_NOT_VISIBLE.fullmatch(line) for line in lines)


def retry_after_seconds(message: str, *, cap: float = RETRY_AFTER_CAP_SEC) -> float | None:
    """Read the server's own wait out of a fetch failure, bounded by ``cap``.

    Pre: ``cap`` is positive. Post: the hinted seconds when the message names a rate
    limit *and* carries a positive numeric ``Retry-After`` within ``cap``; ``None``
    otherwise. A hint on a non-rate-limit failure is ignored — it is not this class of
    weather — and an over-cap hint returns ``None`` so the caller fails closed rather
    than spending the job asleep (#4788).
    """
    if cap <= 0:
        raise ValueError(f"retry-after cap must be positive, got {cap}")
    if not message.strip() or not _RATE_LIMIT_STATUS.search(message):
        return None
    match = _RETRY_AFTER.search(message)
    if match is None:
        return None
    seconds = float(match.group(1))
    if seconds <= 0 or seconds > cap:
        return None
    return seconds


def is_retryable_fetch_error(message: str) -> bool:
    """Return True only when a fetch failure is known transport noise, never a verdict.

    Contract: the empty string and every unrecognised message return False, so an
    unknown failure keeps the fatal handling it has today. The retryable class is
    disjoint from :func:`is_repo_access_error` — a permission answer is definitive,
    and retrying it would hide exactly the evidence #4547 needs.

    A rate limit joins the class only when GitHub attaches an in-budget ``Retry-After``,
    which turns "wait and ask again" into an instruction the pass can follow; a bare 429
    stays fatal so a quota exhaustion is still reported as one (#4788).
    """
    if not message.strip():
        return False
    if _RETRYABLE_FETCH_STATUS.search(message):
        return True
    if retry_after_seconds(message) is not None:
        return True
    lowered = message.lower()
    return any(marker in lowered for marker in _RETRYABLE_FETCH_MARKERS)


def is_graphql_resource_limit_error(message: str) -> bool:
    """True when GitHub rejected the *size* of a request, not the token or the transport.

    Contract: the class is disjoint from :func:`is_repo_access_error` and from
    :func:`is_retryable_fetch_error`. The answer is deterministic for a given document, so
    repeating the same request cannot clear it — the only useful reaction is to ask for
    fewer nodes, which is what :func:`slimmer_page_size` decides (#4796).
    """
    return _GRAPHQL_RESOURCE_LIMIT_MARKER in message.lower()


def slimmer_page_size(
    message: str,
    page_size: int,
    *,
    ladder: Sequence[int] = OPEN_PR_PAGE_LADDER,
) -> int | None:
    """Return the next page size to try when ``message`` is a GraphQL resource limit.

    Pre: ``ladder`` holds the page sizes the driver may use.
    Post: the largest ladder step below ``page_size`` for a resource-limit failure, else
    ``None`` — so a page already at the floor, an access denial and a plain transport blip
    all keep the handling they have today.
    """
    if not is_graphql_resource_limit_error(message):
        return None
    smaller = [size for size in ladder if size < page_size]
    return max(smaller) if smaller else None


def scan_row(repo: str, outcome: str, scanned_at: str, reason: str = "") -> dict[str, Any]:
    """Build one per-repo scan-ledger row (#4779).

    Pre: ``outcome`` is in :data:`SCAN_OUTCOMES`, and an unreadable outcome carries a
    non-empty ``reason``.
    Post: the row names the repo, what its fetch did and when it was attempted, and no
    queue counts — so an unreadable repo can never be read as an empty queue.
    """
    if outcome not in SCAN_OUTCOMES:
        raise ValueError(f"unknown scan outcome: {outcome!r}")
    if outcome not in _SCANNED_OUTCOMES and not reason.strip():
        raise ValueError(f"unreadable scan outcome {outcome!r} needs a reason")
    return {"repo": repo, "outcome": outcome, "scanned_at": scanned_at, "reason": reason}


def _first_fetch_error_line(message: str) -> str:
    """Post: a non-empty single-line reason for a repo the pass could not read (#4779)."""
    for line in _access_denial_lines(message):
        if line:
            return line
    return _UNREADABLE_REASON_FALLBACK


def scanned_repos_from_ledger(ledger: Sequence[Mapping[str, Any]]) -> list[str]:
    """Repo names whose ledger row says the queue was actually read."""
    return [str(row.get("repo") or "") for row in ledger if str(row.get("outcome")) in _SCANNED_OUTCOMES]


def unreadable_repos_from_ledger(ledger: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Repo names, outcomes, reasons and attempt times for every repo that was not read."""
    return [
        {
            "repo": str(row.get("repo") or ""),
            "outcome": str(row.get("outcome") or ""),
            "reason": str(row.get("reason") or "") or _UNREADABLE_REASON_FALLBACK,
            "scanned_at": str(row.get("scanned_at") or ""),
        }
        for row in ledger
        if str(row.get("outcome")) not in _SCANNED_OUTCOMES
    ]


def coverage_status_for_ledger(
    ledger: Sequence[Mapping[str, Any]],
    *,
    configured: Sequence[str] = SHEPHERD_REPOS,
) -> str:
    """Return ``complete`` only when every configured repo was read, else ``partial``.

    Pre: ``ledger`` holds at most one row per attempted repo.
    Post: fail closed — an empty ledger, no configured repos, a duplicated repo row or a
    configured repo missing from the ledger all return :data:`COVERAGE_PARTIAL`, because
    none of them prove a fleet-wide sweep (#4779).
    """
    if not ledger or not configured:
        return COVERAGE_PARTIAL
    repos = [str(row.get("repo") or "") for row in ledger]
    if len(set(repos)) != len(repos):
        return COVERAGE_PARTIAL
    outcomes = dict(zip(repos, [str(row.get("outcome") or "") for row in ledger], strict=True))
    if not all(outcomes.get(repo) in _SCANNED_OUTCOMES for repo in configured):
        return COVERAGE_PARTIAL
    return COVERAGE_COMPLETE


def _as_utc(value: str) -> datetime | None:
    """Parse an ISO-8601 stamp into UTC; ``None`` for blank or malformed text."""
    text = (value or "").strip().replace("Z", "+00:00")
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def oldest_queued_pr_age_minutes(nodes: Sequence[Mapping[str, Any]], *, now: datetime) -> float | None:
    """Age of the oldest open PR actually sitting in a merge queue (#5079, #5096).

    Post: minutes since the current merge-queue entry ``enqueuedAt`` for queued
    PRs only, ``None`` when nothing is queued or ``enqueuedAt`` is unavailable.
    ``createdAt`` is never used as a fallback, so a long-lived PR newly enqueued
    cannot inflate the queue age.
    """
    moment = now if now.tzinfo else now.replace(tzinfo=UTC)
    ages: list[float] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        entry = node.get("mergeQueueEntry")
        if not isinstance(entry, Mapping) or entry.get("position") is None:
            continue
        enqueued = _as_utc(str(entry.get("enqueuedAt") or ""))
        if enqueued is not None:
            ages.append(max(0.0, (moment - enqueued).total_seconds() / 60.0))
    return max(ages) if ages else None


def holds_read_terminal(guards: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The last terminal ``holds_read`` record of a pass, or ``None`` when none reported."""
    terminal: Mapping[str, Any] | None = None
    for record in guards:
        if record.get("guard") == "holds_read" and record.get("status") in HOLD_READ_TERMINAL_STATUSES:
            terminal = record
    return terminal


def holds_read_state(guards: Sequence[Mapping[str, Any]]) -> str:
    """The pass's hold-read state: ``read``, ``disabled`` or ``unavailable`` (#5205).

    Post: the state of the last terminal record, from :data:`HOLDS_STATE_BY_TERMINAL`;
    ``unavailable`` when there is none. A read that never reported cannot prove a
    clean hold set, and is never reported as disabled either - those two collapses
    are what make an outage look like a bill of health.
    """
    terminal = holds_read_terminal(guards)
    if terminal is None:
        return HOLDS_STATE_UNAVAILABLE
    return HOLDS_STATE_BY_TERMINAL[str(terminal.get("status"))]


def holds_read_reason(guards: Sequence[Mapping[str, Any]]) -> str | None:
    """The bounded reason of an unavailable hold read, from its terminal record.

    Post: ``None`` for a read or a proven-disabled read; otherwise the terminal
    record's own detail behind the :data:`HOLDS_UNAVAILABLE_PREFIX`, so a mode that
    tolerates the failure can still cite it.
    """
    terminal = holds_read_terminal(guards)
    if terminal is None or str(terminal.get("status")) != HOLDS_UNAVAILABLE_PREFIX:
        return None
    detail = str(terminal.get("detail") or "")
    return f"{HOLDS_UNAVAILABLE_PREFIX}:{detail}" if detail else HOLDS_UNAVAILABLE_PREFIX


def hold_read_snapshot(reason: str | None, *, checked_at: str, state: str | None = None) -> dict[str, Any]:
    """Availability of the hub hold read (#5079).

    Post: ``ok`` only for a read with no error. A failed read is ``stale`` when it was
    a timeout/unreachable attempt, ``missing`` when it was never configured or
    recorded, and ``disabled`` when holds are proven switched off. ``state`` is one of
    :data:`HOLDS_STATE_READ` / :data:`HOLDS_STATE_DISABLED` /
    :data:`HOLDS_STATE_UNAVAILABLE`, never inferred from silence when the caller knows
    it (#5205).
    """
    text = (reason or "").strip()
    resolved = state or (HOLDS_STATE_UNAVAILABLE if text else HOLDS_STATE_READ)
    if resolved == HOLDS_STATE_DISABLED:
        return {
            "available": False,
            "status": HOLD_READ_DISABLED,
            "state": resolved,
            "transport": HOLD_TRANSPORT_NONE,
            "reason": "",
            "checked_at": checked_at,
        }
    if not text:
        if resolved == HOLDS_STATE_UNAVAILABLE:
            # Known unavailable, but the reason was not handed to this consumer: say
            # so instead of presenting an outage as a clean read.
            return {
                "available": False,
                "status": HOLD_READ_MISSING,
                "state": resolved,
                "transport": HOLD_TRANSPORT_UNKNOWN,
                "reason": "",
                "checked_at": checked_at,
            }
        return {
            "available": True,
            "status": HOLD_READ_OK,
            "state": resolved,
            "transport": "ok",
            "reason": "",
            "checked_at": checked_at,
        }
    status = (
        HOLD_READ_STALE
        if text.startswith((f"{HOLDS_UNAVAILABLE_PREFIX}:unreachable", f"{HOLDS_STALE_STATUS}:"))
        else HOLD_READ_MISSING
    )
    # ``transport`` names how the read itself ended, so a consumer can tell a timeout
    # from any other staleness without parsing the reason string (#5205).
    return {
        "available": False,
        "status": status,
        "state": resolved,
        "transport": hold_read_transport(text),
        "reason": text,
        "checked_at": checked_at,
    }


def fleet_scan_snapshot(
    ledger: Sequence[Mapping[str, Any]],
    last_complete_passes: Mapping[str, str] | None,
    *,
    now: datetime,
    configured: Sequence[str] = SHEPHERD_REPOS,
    stale_after_minutes: int = FLEET_SCAN_STALE_MINUTES,
) -> dict[str, Any]:
    """7-repo scan coverage plus the last complete fleet scan (#5079).

    Post: ``status`` is ``complete`` only when every configured repo was read this
    pass. ``freshness`` is ``missing`` without a complete history, ``stale`` when that
    history is older than ``stale_after_minutes``, else ``fresh``.
    """
    moment = now if now.tzinfo else now.replace(tzinfo=UTC)
    scanned = set(scanned_repos_from_ledger(ledger))
    required = list(configured)
    missing = [repo for repo in required if repo not in scanned]
    history = {repo: _as_utc(str((last_complete_passes or {}).get(repo) or "")) for repo in required}
    if required and all(history[repo] is not None for repo in required):
        last_complete = min(stamp for stamp in history.values() if stamp is not None)
        last_complete_stamp: str | None = utc_stamp(last_complete)
        age_minutes = (moment - last_complete).total_seconds() / 60.0
        freshness = "stale" if age_minutes > stale_after_minutes else "fresh"
    else:
        last_complete_stamp = None
        freshness = "missing"
    return {
        "required_repos": len(required),
        "scanned_repos": len(required) - len(missing),
        "status": COVERAGE_COMPLETE if required and not missing else COVERAGE_PARTIAL,
        "last_complete_fleet_scan_utc": last_complete_stamp,
        "freshness": freshness,
        "missing_repos": missing,
    }


def queue_slo_snapshot(
    *,
    oldest_queued_pr_age_minutes: float | None,
    hold_read: Mapping[str, Any],
    scan_coverage: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble the Queue SLO block so a green aggregate cannot mask a red input (#5079).

    Post: ``aggregate_ok`` is true only when the hold read is available and the scan is
    complete and fresh; ``masked_reasons`` names every input that is not.
    """
    masked: list[str] = []
    if not hold_read.get("available"):
        masked.append(f"hold_read_{hold_read.get('status')}")
    if scan_coverage.get("status") != COVERAGE_COMPLETE:
        masked.append(f"scan_coverage_{scan_coverage.get('status')}")
    elif scan_coverage.get("freshness") != "fresh":
        masked.append(f"scan_coverage_{scan_coverage.get('freshness')}")
    return {
        "oldest_queued_pr_age_minutes": oldest_queued_pr_age_minutes,
        "hold_read": dict(hold_read),
        "scan_coverage": dict(scan_coverage),
        "aggregate_ok": not masked,
        "masked_reasons": masked,
    }


def _pr_file_metadata(node: Mapping[str, Any]) -> tuple[tuple[str, ...], int, int, bool]:
    files_block = node.get("files") if isinstance(node.get("files"), Mapping) else {}
    file_nodes = (files_block.get("nodes") or []) if isinstance(files_block, Mapping) else []
    paths = tuple(str(n.get("path") or "") for n in file_nodes if isinstance(n, Mapping) and n.get("path"))
    page_info = files_block.get("pageInfo") if isinstance(files_block, Mapping) else {}
    has_next = bool((page_info or {}).get("hasNextPage")) if isinstance(page_info, Mapping) else False
    additions = int(node.get("additions") or 0)
    deletions = int(node.get("deletions") or 0)
    return paths, additions, deletions, not has_next


def count_armed_open_pull_requests(nodes: Sequence[Mapping[str, Any]]) -> int:
    """Count open PRs that actually have auto-merge enabled (#4265)."""
    return sum(1 for node in nodes if isinstance(node, Mapping) and node.get("autoMergeRequest") is not None)


def stitch_connection_pages(pages: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """Concatenate one GraphQL connection's pages into a single block (#4796).

    Post: nodes keep page order, ``pageInfo`` is the last page's, and ``totalCount`` is the
    number of nodes actually read — a stitched connection never claims more PRs than it has.
    """
    nodes: list[Mapping[str, Any]] = []
    for page in pages:
        if not isinstance(page, Mapping):
            continue
        raw_nodes = page.get("nodes") or []
        if isinstance(raw_nodes, list):
            nodes.extend(n for n in raw_nodes if isinstance(n, Mapping))
    last = pages[-1] if pages else {}
    page_info = last.get("pageInfo") if isinstance(last, Mapping) else {}
    if not isinstance(page_info, Mapping):
        page_info = {}
    return {
        "totalCount": len(nodes),
        "nodes": nodes,
        "pageInfo": page_info,
    }


def stitch_armed_pull_request_pages(pages: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """Concatenate armed ``pullRequests`` pages into one connection block (#4265)."""
    return stitch_connection_pages(pages)


def connection_has_next_page(block: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Return (hasNextPage, endCursor) from any GraphQL connection block (#4796)."""
    page_info = block.get("pageInfo")
    if not isinstance(page_info, Mapping):
        return False, None
    has_next = bool(page_info.get("hasNextPage"))
    cursor = page_info.get("endCursor")
    end_cursor = cursor if isinstance(cursor, str) and cursor else None
    return has_next, end_cursor


def armed_pull_requests_has_next_page(armed_block: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Return (hasNextPage, endCursor) from an armed PR GraphQL connection."""
    return connection_has_next_page(armed_block)


def graphql_nodes(payload: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], int, int]:
    """Return open PR nodes, armed count, merge-queue depth from one GraphQL response."""
    repo = payload.get("repository") if isinstance(payload, Mapping) else {}
    if not isinstance(repo, Mapping):
        return [], 0, 0
    mq = (repo.get("mergeQueue") or {}).get("entries") or {}
    queue_depth = int(mq.get("totalCount") or 0) if isinstance(mq, Mapping) else 0
    armed_block = repo.get("armedPullRequests") or {}
    armed_nodes = (armed_block.get("nodes") or []) if isinstance(armed_block, Mapping) else []
    armed_models_filtered = [n for n in armed_nodes if isinstance(n, Mapping)]
    armed_count = count_armed_open_pull_requests(armed_models_filtered)
    pr_block = repo.get("pullRequests") or {}
    nodes = (pr_block.get("nodes") or []) if isinstance(pr_block, Mapping) else []
    return [n for n in nodes if isinstance(n, Mapping)], armed_count, queue_depth


def hub_hold_blocks_pr(
    *,
    repo: str,
    pr_number: int,
    holds: Sequence[Mapping[str, Any]],
) -> str:
    """Return a reason when an active schedule hold on the hub names this PR.

    Post: a row the reader cannot interpret blocks (``hub_hold_unreadable:<problem>``)
    instead of reading as "no hold applies": a malformed record and an empty hold set
    must never look the same.
    """
    repo_name = repo.rsplit("/", 1)[-1].lower()
    for hold in holds:
        problem = hold_row_problem(hold)
        if problem:
            return f"hub_hold_unreadable:{problem}"
        if not hold.get("active", True):
            continue
        # No default: the row contract above already refused an absent or unknown kind,
        # so an unreadable kind can never be silently read as a schedule hold.
        if hold.get("kind") != "schedule":
            continue
        applies = [str(a).strip() for a in hold["applies_to"]]
        if not any(a == "*" or a.lower() == f"repo:{repo_name}" for a in applies):
            continue
        text = str(hold.get("text") or "")
        if re.search(rf"(?:PR\s*#|#){pr_number}\b", text, re.IGNORECASE):
            return "hub_hold"
    return ""


def _only_older_head_change_requests(node: Mapping[str, Any]) -> bool:
    """Prove aggregate CHANGES_REQUESTED is entirely older-head state (#4852).

    Missing or truncated evidence is never supersession. This only lets the
    candidate reach the existing independent exact-head PASS and veto gates;
    it neither dismisses GitHub reviews nor supplies an approval.
    """
    head = head_sha_or_empty(node.get("headRefOid"))
    reviews = node.get("reviews") or {}
    rows = reviews.get("nodes") or []
    info = reviews.get("pageInfo")
    if not head or not isinstance(info, Mapping):
        return False
    if info.get("hasPreviousPage") or info.get("hasNextPage") or reviews.get("totalCount") != len(rows):
        return False
    requests = [r for r in rows if isinstance(r, Mapping) and r.get("state") == "CHANGES_REQUESTED"]
    for request in requests:
        commit = request.get("commit")
        oid = head_sha_or_empty(commit.get("oid")) if isinstance(commit, Mapping) else ""
        # A truncated or malformed pin cannot establish that a veto is obsolete.
        if not oid or oid.startswith(head) or head.startswith(oid):
            return False
    return bool(requests)


def pre_filter_skip_reason(
    node: Mapping[str, Any],
    *,
    repo: str,
    skip_list: frozenset[tuple[str, int]],
    holds: Sequence[Mapping[str, Any]],
) -> str:
    number = int(node.get("number") or 0)
    if (repo, number) in skip_list:
        return "config_skip"
    label_hold = label_blocks_shepherd(node)
    if label_hold:
        return label_hold
    if str(node.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED" and not _only_older_head_change_requests(
        node
    ):
        return "changes_requested"
    merge_state = str(node.get("mergeStateStatus") or "").upper()
    if merge_state and merge_state != "CLEAN":
        return f"merge_state_{merge_state.lower()}"
    checks = _checks_state(node)
    if checks == "FAILURE":
        return "checks_failed"
    if checks == "ERROR":
        return "checks_error"
    if hub_hold_blocks_pr(repo=repo, pr_number=number, holds=holds):
        return "hub_hold"
    return ""


def node_to_candidate(
    repo: str,
    node: Mapping[str, Any],
    *,
    is_drained: bool,
    head_sha: str = "",
    review_passes: Sequence[HeadReviewPass] = (),
    review_pass_ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
    line_cap: int | None = None,
    file_paths: Sequence[str] = (),
    additions: int = 0,
    deletions: int = 0,
    files_complete: bool = True,
    now: datetime | None = None,
    hub_hold_reason: str = "",
) -> PRCandidate:
    number = int(node["number"])
    mergeable = str(node.get("mergeable") or "UNKNOWN").upper()
    merge_state = str(node.get("mergeStateStatus") or "").upper()
    is_behind = merge_state == "BEHIND"
    if mergeable == "CONFLICTING":
        mergeable = "CONFLICTING"
    elif merge_state == "DIRTY":
        mergeable = "CONFLICTING"
    checks = _checks_state(node)
    if checks == "SUCCESS":
        checks_status = "SUCCESS"
    elif checks in {"EXPECTED", "PENDING"}:
        checks_status = "PENDING"
    else:
        checks_status = "FAILURE"
    is_queued = (node.get("mergeQueueEntry") or {}).get("position") is not None
    auto_merge = node.get("autoMergeRequest") is not None
    effective_line_cap = line_cap if line_cap is not None else default_low_risk_line_cap()
    evidence = evidence_from_node(node)
    commits = (node.get("commits") or {}).get("nodes") or []
    last = commits[-1] if commits and isinstance(commits[-1], Mapping) else {}
    head_committed_at = str((last.get("commit") or {}).get("committedDate") or "")
    timeline_events = (node.get("timelineItems") or {}).get("nodes") or []
    comments = (node.get("comments") or {}).get("nodes") or []
    label_names = _label_names(node)
    owner_release_at = str(evidence["owner_release_at"])
    superseding_pass_at = qualifying_superseding_pass(
        review_passes,
        pr=number,
        head_sha=head_sha,
        removal_actors=evidence["queue_removal_actors"],
        now=now,
        ttl_hours=review_pass_ttl_hours,
    )
    retry_suppressed, retry_detail = has_deterministic_failure_or_unauthorized_requeue(
        timeline_events,
        comments,
        head_sha=head_sha,
        head_committed_at=head_committed_at,
        superseding_pass_at=superseding_pass_at,
        owner_release_at=owner_release_at,
        force_hold=stale_hold_label_present(label_names),
    )
    return PRCandidate(
        repo=repo,
        pr_number=number,
        title=str(node.get("title") or ""),
        is_draft=bool(node.get("isDraft")),
        mergeable=mergeable,
        is_behind=is_behind,
        checks_status=checks_status,
        labels=label_names,
        is_queued=is_queued,
        auto_merge_enabled=auto_merge,
        bounces=count_queue_bounces(node),
        is_drained=is_drained,
        is_exempt=classify_pr_create_exemption(title=str(node.get("title") or ""), labels=label_names),
        head_sha=head_sha,
        review_passes=tuple(review_passes),
        review_decision=str(node.get("reviewDecision") or ""),
        file_paths=tuple(file_paths),
        additions=additions,
        deletions=deletions,
        line_cap=effective_line_cap,
        files_complete=files_complete,
        review_pass_ttl_hours=review_pass_ttl_hours,
        head_committed_at=str(evidence["head_committed_at"]),
        queue_removals=evidence["queue_removals"],
        merge_group_failures=evidence["merge_group_failures"],
        comment_bodies=evidence["comment_bodies"],
        queue_history_truncated=bool(evidence["queue_history_truncated"]),
        comments_truncated=bool(evidence["comments_truncated"]),
        checks_truncated=bool(evidence["checks_truncated"]),
        failed_fix_passes=failed_fix_passes_from_cycle(
            review_passes,
            ci_failures_from_commits(node, pr=number),
            pr=number,
        ),
        retry_suppressed=retry_suppressed,
        retry_suppressed_detail=retry_detail,
        now=now,
        owner_release_at=owner_release_at,
        hub_hold_reason=hub_hold_reason,
        superseding_pass_at=superseding_pass_at,
    )


def normalize_pass_decision(decision: ShepherdDecision) -> ShepherdDecision:
    """Shepherd pass never updates branches (#Bob merge-rate)."""
    if decision.action == ShepherdAction.UPDATE_BRANCH:
        return ShepherdDecision(
            ShepherdAction.SKIP,
            decision.pr_number,
            decision.repo,
            reason=decision.reason,
            detail="behind base; shepherd pass does not update branches",
            priority=decision.priority,
        )
    return decision


def plan_repo_disarms(
    repo: str,
    nodes: Sequence[Mapping[str, Any]],
    *,
    skip_list: frozenset[tuple[str, int]],
    holds: Sequence[Mapping[str, Any]],
    live: bool,
    line_cap: int | None = None,
    review_passes: Sequence[HeadReviewPass] = (),
    review_pass_ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
    drained: bool = False,
) -> list[PassAction]:
    """Plan disarm actions for queued/armed PRs with a fresh FIX-NEEDED or active hub hold (#4618, #5368).

    Runs even when the merge queue is in backoff (arming is throttled, safety disarm is not).

    Pre: ``holds`` are hub hold rows (unreadable rows fail closed via :func:`hub_hold_blocks_pr`).
    Post: active hub holds emit ``DISARM`` actions for armed/queued PRs only; unarmed/unqueued
    PRs are never disarmed. ``skip_list`` gates arming only.

    Disarm is evaluated before the arm pre-filter (#4708): the pre-filter rejects queued,
    blocked, unstable, changes-requested and failing PRs, which are exactly the PRs whose
    head-bound FIX-NEEDED or active hub hold must still dequeue/disarm them.
    """
    effective_line_cap = line_cap if line_cap is not None else default_low_risk_line_cap()
    is_drained = drained
    actions: list[PassAction] = []
    for node in nodes:
        if node.get("isDraft"):
            continue
        paths, additions, deletions, files_complete = _pr_file_metadata(node)
        number = int(node["number"])
        head = head_sha_or_empty(node.get("headRefOid"))
        node_comments = (node.get("comments") or {}).get("nodes") or []
        author_login = str((node.get("author") or {}).get("login") or "")
        contributors = pr_contributors_from_node(node)
        comment_passes = collect_review_passes_from_comments(
            node_comments, pr=number, author_login=author_login, contributors=contributors
        )
        node_reviews = (node.get("reviews") or {}).get("nodes") or []
        github_passes = collect_review_passes_from_github_reviews(
            node_reviews, pr=number, author_login=author_login, contributors=contributors
        )
        store_passes = filter_independent_store_passes(
            review_passes, author_login=author_login, contributors=contributors
        )
        all_passes = (*store_passes, *comment_passes, *github_passes)
        hub_hold = hub_hold_blocks_pr(repo=repo, pr_number=number, holds=holds)
        cand = node_to_candidate(
            repo,
            node,
            is_drained=is_drained,
            head_sha=head,
            review_passes=all_passes,
            review_pass_ttl_hours=review_pass_ttl_hours,
            line_cap=effective_line_cap,
            file_paths=paths,
            additions=additions,
            deletions=deletions,
            files_complete=files_complete,
            hub_hold_reason=hub_hold,
        )
        gate = evaluate_pr_shepherd_eligibility(cand)
        if gate.action != ShepherdAction.DISARM:
            continue
        actions.append(
            PassAction(
                repo=repo,
                pr_number=number,
                head_sha=head,
                strategy="disarm",
                dry_run=not live,
                detail=gate.detail,
                kind="disarm",
            )
        )
    return actions


def _skip_row_from_gate(repo: str, number: int, gate: ShepherdDecision) -> dict[str, Any]:
    """Audit row for a non-arm decision. A fix-pass cap carries the Barb escalation."""
    if gate.reason == IneligibleReason.FIX_PASS_CAP:
        row: dict[str, Any] = {"repo": repo, "pr": number, "reason": gate.reason.value}
        if gate.escalation:
            row["escalation"] = {
                "audience": FIX_PASS_ESCALATION_AUDIENCE,
                "mark": FIX_PASS_ESCALATION_MARK,
                "notice": gate.escalation,
            }
        return row
    if gate.reason == IneligibleReason.NO_EXACT_HEAD_PASS:
        reason = f"no_approval:{gate.detail}"
    else:
        reason = gate.reason.value if gate.reason else gate.detail or "skip"
    return {"repo": repo, "pr": number, "reason": reason}


def plan_repo_pass(
    repo: str,
    nodes: Sequence[Mapping[str, Any]],
    *,
    skip_list: frozenset[tuple[str, int]],
    holds: Sequence[Mapping[str, Any]],
    armed_count: int,
    queue_depth: int,
    live: bool,
    line_cap: int | None = None,
    review_passes: Sequence[HeadReviewPass] = (),
    review_pass_ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
    hold_reason: HoldReasonFn | None = None,
    drained: bool = False,
    now: datetime | None = None,
    admission_events: list[dict[str, Any]] | None = None,
) -> tuple[list[PassAction], list[dict[str, Any]], bool]:
    """Plan arm actions for one repo. Returns actions, skip audit rows, backoff flag.

    With ``drained`` only PRs exempt from drain mode (CI, security, red-main, runner) are armed.
    """
    if armed_count + queue_depth > QUEUE_BACKOFF_THRESHOLD:
        return [], [], True
    effective_line_cap = line_cap if line_cap is not None else default_low_risk_line_cap()
    is_drained = drained
    candidates: list[PRCandidate] = []
    skip_rows: list[dict[str, Any]] = []
    eligibility_by_pr: dict[int, str] = {}
    fresh: list[dict[str, Any]] = []
    by_pr: dict[int, dict[str, Any]] = {}

    def _note(event: dict[str, Any]) -> None:
        fresh.append(event)
        if event.get("event") == "eligibility_decision":
            by_pr[int(event["pr"])] = event

    for node in nodes:
        number = int(node["number"])
        head = head_sha_or_empty(node.get("headRefOid"))
        if node.get("isDraft"):
            observe_subq_snap(repo=repo, node=node, authoritative_reason="draft")
            continue
        pre = pre_filter_skip_reason(node, repo=repo, skip_list=skip_list, holds=holds)
        # Advisory only: records agreement / hold conflicts; never changes `pre`.
        observe_subq_snap(repo=repo, node=node, authoritative_reason=pre)
        checks_pre = pre if pre in {"checks_failed", "checks_error"} else ""
        if pre and not checks_pre:
            skip_rows.append({"repo": repo, "pr": number, "reason": pre})
            _note(skipped_eligibility(repo=repo, pr=number, head_sha=head, reason=pre))
            _note(merge_group_start_event(repo=repo, pr=number, head_sha=head, entry=node.get("mergeQueueEntry")))
            continue
        paths, additions, deletions, files_complete = _pr_file_metadata(node)
        node_comments = (node.get("comments") or {}).get("nodes") or []
        author_login = str((node.get("author") or {}).get("login") or "")
        contributors = pr_contributors_from_node(node)
        comment_passes = collect_review_passes_from_comments(
            node_comments, pr=number, author_login=author_login, contributors=contributors
        )
        node_reviews = (node.get("reviews") or {}).get("nodes") or []
        github_passes = collect_review_passes_from_github_reviews(
            node_reviews, pr=number, author_login=author_login, contributors=contributors
        )
        store_passes = filter_independent_store_passes(
            review_passes, author_login=author_login, contributors=contributors
        )
        all_passes = (*store_passes, *comment_passes, *github_passes)
        cand = node_to_candidate(
            repo,
            node,
            is_drained=is_drained,
            head_sha=head,
            review_passes=all_passes,
            review_pass_ttl_hours=review_pass_ttl_hours,
            line_cap=effective_line_cap,
            file_paths=paths,
            additions=additions,
            deletions=deletions,
            files_complete=files_complete,
            now=now,
        )
        gate = evaluate_pr_shepherd_eligibility(cand)
        posture = evidence_posture(cand, gate)
        decision_event = eligibility_event(cand, gate, posture)
        _note(decision_event)
        _note(merge_group_start_event(repo=repo, pr=number, head_sha=head, entry=node.get("mergeQueueEntry")))
        if checks_pre and gate.reason != IneligibleReason.FIX_PASS_CAP:
            decision_event["eligible"] = False
            decision_event["action"] = "skip"
            decision_event["reason"] = checks_pre
            skip_rows.append({"repo": repo, "pr": number, "reason": checks_pre})
            continue
        if gate.action != ShepherdAction.AUTO_ARM:
            if gate.action == ShepherdAction.SKIP:
                skip_rows.append(_skip_row_from_gate(repo, number, gate))
            continue
        timeline_events = (node.get("timelineItems") or {}).get("nodes") or []
        ejection = latest_bot_ejection(timeline_events, head_committed_at=cand.head_committed_at)
        if ejection is not None:
            automerge_guard.record_queue_ejection(
                repo,
                number,
                head_sha=head,
                ejected_at=str(ejection["createdAt"]),
                reason=str(ejection["reason"]),
            )
        stop = same_head_bot_ejection_stop(
            timeline_events, node_comments, head_committed_at=cand.head_committed_at
        ) or automerge_guard.ledger_refusal_reason(repo, number, head)
        if stop:
            decision_event["eligible"] = False
            decision_event["action"] = "skip"
            decision_event["reason"] = stop
            skip_rows.append({"repo": repo, "pr": number, "reason": stop})
            continue
        eligibility_by_pr[number] = "reviewed"
        candidates.append(cand)
    decisions = [normalize_pass_decision(d) for d in rank_candidates_for_shepherding(candidates)]
    cap = _repo_arm_cap(repo)
    actions: list[PassAction] = []
    for decision in decisions:
        if decision.action != ShepherdAction.AUTO_ARM:
            if decision.action == ShepherdAction.SKIP:
                skip_rows.append(
                    {
                        "repo": repo,
                        "pr": decision.pr_number,
                        "reason": (decision.reason.value if decision.reason else decision.detail or "skip"),
                    }
                )
            continue
        if len(actions) >= cap:
            recorded = by_pr.get(decision.pr_number)
            if recorded is not None:
                recorded["eligible"] = False
                recorded["action"] = "skip"
                recorded["reason"] = "per_pass_cap"
            skip_rows.append({"repo": repo, "pr": decision.pr_number, "reason": "per_pass_cap"})
            continue
        head = ""
        for node in nodes:
            if int(node.get("number") or 0) == decision.pr_number:
                head = head_sha_or_empty(node.get("headRefOid"))
                break
        if hold_reason is not None:
            hold = hold_reason(repo, decision.pr_number)
            if hold:
                recorded = by_pr.get(decision.pr_number)
                if recorded is not None:
                    recorded["eligible"] = False
                    recorded["action"] = "skip"
                    recorded["reason"] = f"merge_hold:{hold}"
                skip_rows.append(
                    {
                        "repo": repo,
                        "pr": decision.pr_number,
                        "reason": f"merge_hold:{hold}",
                    }
                )
                continue
        flag = decision.merge_flag or get_auto_merge_flag(repo)
        strategy = "squash" if "squash" in flag else "merge"
        actions.append(
            PassAction(
                repo=repo,
                pr_number=decision.pr_number,
                head_sha=head,
                strategy=strategy,
                dry_run=not live,
                detail=decision.detail,
                eligibility=eligibility_by_pr.get(decision.pr_number, ""),
            )
        )
    if admission_events is not None:
        admission_events.extend(fresh)
        for event in fresh:
            emit_admission_event(event)
    return actions, skip_rows, False


def _fetch_repo_payload(
    full: str,
    config: PassConfig,
    fetch_graphql: Callable[[str, str], Mapping[str, Any]],
    summary: PassSummary,
) -> tuple[Mapping[str, Any], int]:
    """Fetch one repo's snapshot, retrying only known-transient gh failures (#4547).

    The snapshot is read-only, so repeating it cannot arm or disarm anything twice.
    The final failure is re-raised unchanged so ``summary.errors`` keeps its current
    text; every repo that needed a retry is recorded in ``summary.fetch_retries``
    whether it recovered or not, which is the evidence #4547 has been missing.

    Post: returns the payload and the number of attempts it took (1 means no retry),
    which is what lets the pass label that repo ``retried_ok`` in the scan ledger (#4779).
    The wait is GitHub's own ``Retry-After`` when the failure carried one, and the
    jittered exponential backoff otherwise (#4788).
    """
    owner, name = full.split("/", 1)
    errors: list[str] = []
    while True:
        try:
            payload = fetch_graphql(owner, name)
        except OSError as exc:
            message = str(exc)
            errors.append(message)
            if len(errors) >= max(1, config.fetch_attempts) or not is_retryable_fetch_error(message):
                if len(errors) > 1:
                    summary.fetch_retries.append({"repo": full, "attempts": len(errors), "errors": list(errors)})
                raise
            log.warning(
                "merge shepherd retrying %s after transient gh failure (attempt %d): %s",
                full,
                len(errors),
                message,
            )
            hint = retry_after_seconds(message, cap=config.retry_after_cap_sec)
            jitter = config.rng() * config.fetch_backoff_sec * (2 ** (len(errors) - 1))
            config.sleep(hint if hint is not None else jitter)
            continue
        if errors:
            summary.fetch_retries.append({"repo": full, "attempts": len(errors) + 1, "errors": list(errors)})
            log.warning("merge shepherd recovered %s after %d transient failure(s)", full, len(errors))
            return payload, len(errors) + 1
        return payload, 1


def run_merge_shepherd_pass(
    *,
    config: PassConfig,
    fetch_graphql: Callable[[str, str], Mapping[str, Any]],
    holds: Sequence[Mapping[str, Any]] | None = None,
) -> PassSummary:
    """Execute a read-only pass over fleet repos and return a JSON-serializable summary."""
    skip_path = config.skip_path or default_skip_path(config.repo_root)
    skip_list = load_skip_list(skip_path)
    hold_rows = list(holds or ())
    summary = PassSummary()
    for idx, full in enumerate(SHEPHERD_REPOS):
        now_at = config.now()
        scanned_at = utc_stamp(now_at)
        if config.pass_budget is not None and config.pass_budget.pass_exhausted():
            reason = PASS_BUDGET_EXHAUSTED_PREFIX
            log.warning(
                "merge shepherd wall-clock budget exhausted before %s; returning partial payload",
                full,
            )
            summary.errors.append(reason)
            summary.partial = True
            summary.status = "partial"
            for remaining in SHEPHERD_REPOS[idx:]:
                summary.scan_ledger.append(scan_row(remaining, SCAN_BUDGET_EXHAUSTED, scanned_at, reason))
            break
        try:
            payload, attempts = _fetch_repo_payload(full, config, fetch_graphql, summary)
        except OSError as exc:
            message = str(exc)
            if is_repo_access_error(message):
                reason = _access_denial_lines(message)[0]
                log.warning("merge shepherd skipping inaccessible repo %s: %s", full, reason)
                summary.inaccessible_repos.append({"repo": full, "reason": reason})
                summary.scan_ledger.append(scan_row(full, SCAN_UNREADABLE_ACCESS, scanned_at, reason))
            else:
                summary.errors.append(f"{full}: {exc}")
                outcome = (
                    SCAN_BUDGET_EXHAUSTED
                    if ("open_prs_scan_budget_exhausted" in message or "open_prs_pagination_exceeded_pages" in message)
                    else SCAN_FETCH_ERROR
                )
                summary.scan_ledger.append(scan_row(full, outcome, scanned_at, _first_fetch_error_line(message)))
            continue
        incomplete_reads = payload.get("incomplete_pr_reads")
        if incomplete_reads:
            reason = _first_fetch_error_line(str(incomplete_reads[0]))
            summary.errors.append(f"{full}: incomplete PR reads: {reason}")
            summary.scan_ledger.append(scan_row(full, SCAN_FETCH_ERROR, scanned_at, reason))
        else:
            summary.scan_ledger.append(scan_row(full, SCAN_RETRIED_OK if attempts > 1 else SCAN_SCANNED, scanned_at))
            summary.completed_scans[full] = utc_stamp(config.now())
        nodes, armed_count, queue_depth = graphql_nodes(payload)
        for node in nodes:
            summary.removal_receipts.extend(removal_receipts(full, node))
        if config.isa18_observer is not None:
            try:
                config.isa18_observer(full, queue_depth, nodes)
            except Exception:
                log.exception("isa18 observer failed for %s", full)
        repo_passes = collect_review_passes_from_store(
            store=config.review_store,
            repo=full.rsplit("/", 1)[-1],
        )
        drained = False
        if drain_gate_enabled():
            try:
                drained = (config.is_drained or directive_drained)(full, len(nodes))
            except (OSError, ValueError) as exc:
                # A throttle, not a safety gate: report it and keep arming.
                summary.errors.append(f"{full}: drain state unreadable: {exc}")
        live_pass = config.live and not config.dry_run
        disarm_actions = plan_repo_disarms(
            full,
            nodes,
            skip_list=skip_list,
            holds=hold_rows,
            live=live_pass,
            line_cap=config.low_risk_line_cap,
            review_passes=repo_passes,
            review_pass_ttl_hours=config.review_pass_ttl_hours,
            drained=drained,
        )
        actions, skips, backoff = plan_repo_pass(
            full,
            nodes,
            skip_list=skip_list,
            holds=hold_rows,
            armed_count=armed_count,
            queue_depth=queue_depth,
            live=live_pass,
            line_cap=config.low_risk_line_cap,
            review_passes=repo_passes,
            review_pass_ttl_hours=config.review_pass_ttl_hours,
            hold_reason=config.hold_reason,
            drained=drained,
            now=now_at,
            admission_events=summary.admission,
        )
        oldest_queued_age = oldest_queued_pr_age_minutes(nodes, now=now_at)
        if oldest_queued_age is not None:
            previous = summary.oldest_queued_pr_age_minutes
            summary.oldest_queued_pr_age_minutes = (
                oldest_queued_age if previous is None else max(previous, oldest_queued_age)
            )
        repo_row = {
            "repo": full,
            "open_prs": len(nodes),
            "armed_count": armed_count,
            "queue_depth": queue_depth,
            "oldest_queued_pr_age_minutes": oldest_queued_age,
            "planned_arms": len(actions),
            "planned_disarms": len(disarm_actions),
            "skipped": len(skips),
        }
        reported = payload.get("check_retrieval")
        if isinstance(reported, Mapping):
            repo_row["check_retrieval"] = dict(reported)
        summary.repos.append(repo_row)
        summary.skipped.extend(skips)
        summary.escalations.extend(row for row in skips if row.get("reason") == IneligibleReason.FIX_PASS_CAP.value)
        for act in disarm_actions:
            summary.disarmed.append(
                {
                    "repo": act.repo,
                    "pr": act.pr_number,
                    "head_sha": act.head_sha,
                    "strategy": act.strategy,
                    "dry_run": act.dry_run,
                    "detail": act.detail,
                }
            )
        if backoff:
            summary.backoff.append(full)
            continue
        for act in actions:
            summary.armed.append(
                {
                    "repo": act.repo,
                    "pr": act.pr_number,
                    "head_sha": act.head_sha,
                    "strategy": act.strategy,
                    "dry_run": act.dry_run,
                    "detail": act.detail,
                    "eligibility": act.eligibility,
                }
            )
    if summary.inaccessible_repos and not summary.repos and not summary.errors:
        # No repo was readable: the token is broken, not one repo's installation.
        summary.errors.append(f"all_repos_inaccessible:{len(summary.inaccessible_repos)}")
    return summary


def summary_to_json(
    summary: PassSummary,
    *,
    last_complete_passes: Mapping[str, str] | None = None,
    now: datetime | None = None,
    hold_read: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ledger = summary.scan_ledger
    last_complete = {**(last_complete_passes or {}), **summary.completed_scans}
    moment = now or _utc_now()
    hold = dict(
        hold_read
        or summary.hold_read
        or hold_read_snapshot(f"{HOLDS_UNAVAILABLE_PREFIX}:not_recorded", checked_at=utc_stamp(moment))
    )
    scan = fleet_scan_snapshot(ledger, last_complete, now=moment)
    queue_slo = queue_slo_snapshot(
        oldest_queued_pr_age_minutes=summary.oldest_queued_pr_age_minutes,
        hold_read=hold,
        scan_coverage=scan,
    )
    payload: dict[str, Any] = {
        "repos": summary.repos,
        "armed": summary.armed,
        "disarmed": summary.disarmed,
        "skipped": summary.skipped,
        "backoff": summary.backoff,
        "errors": summary.errors,
        "inaccessible_repos": summary.inaccessible_repos,
        "fetch_retries": summary.fetch_retries,
        # The ledger is the timestamp authority for every configured repo; the three
        # derived keys are the coverage verdict an operator reads first (#4779).
        "scan_ledger": [
            {
                **row,
                "scan_complete": row["outcome"] in _SCANNED_OUTCOMES,
                "last_complete_pass_utc": last_complete.get(row["repo"]),
            }
            for row in ledger
        ],
        "coverage_status": coverage_status_for_ledger(ledger),
        "scanned_repos": scanned_repos_from_ledger(ledger),
        "unreadable_repos": unreadable_repos_from_ledger(ledger),
        # Oldest queued PR age, hold-read availability and 7-repo coverage in one block;
        # aggregate_ok is false whenever one of them is red (#5079).
        "queue_slo": queue_slo,
        "escalations": summary.escalations,
        "admission": summary.admission,
        "removal_receipts": summary.removal_receipts,
    }
    if summary.partial:
        payload["partial"] = True
    if summary.status:
        payload["status"] = summary.status
    if summary.guards:
        payload["guards"] = summary.guards
    return payload
