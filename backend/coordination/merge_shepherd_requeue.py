"""Suppress automatic requeue after deterministic merge-queue failures (#4658).

A merge_group failure leaves the PR's own checks green, so an armed PR is
pushed back into the queue. Repeated unchanged deterministic failures, and a
manual dequeue with no later retry authorization, stop that loop. A positively
confirmed transient fault gets at most one same-head retry, and only with
passing required checks, an independent exact-head review and no hold; an
unclassified failure is recorded as unknown and never retried (#5271).
A manual dequeue that a newer independent
exact-head PASS postdates is stale and stops holding (#4831). A stale
owner-unarmed note or historical manual dequeue also stops holding when it
is not newer than the owner's approval, an owner unblock, or a
ready-for-review event, unless ``do-not-merge`` or ``needs-canonical-model``
is still on the PR (#4906).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from coordination.merge_shepherd_holds import MergeShepherdHoldLabel

# GitHub's dequeue reason for a failing queue check. ``failed_checks`` stays a
# generic bounce (``count_queue_bounces``) so older fixtures keep that gate.
# A CI_FAILURE reason alone is not deterministic evidence: the production query
# has to return the merge-group check runs on ``beforeCommit``.
MANUAL_REASONS = frozenset({"dequeued", "manual", "manual_dequeue", "manually_removed"})
# Queue-removal reasons that end the queue episode instead of bouncing the PR
# back into it. Defined here, next to the removal receipts, because the
# shepherd's bounce counter imports it from this module.
NOT_A_BOUNCE = frozenset({"merged", "already_merged", "queue_cleared", "roll_back"})
_MERGE_GROUP_EVENT = "merge_group"
_FAILED_CONCLUSIONS = frozenset({"failure", "failed", "timed_out", "cancelled", "canceled", "startup_failure", "stale"})
_TRANSIENT_CONCLUSIONS = frozenset({"cancelled", "canceled", "startup_failure", "stale"})
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_TRANSIENT_MARKERS = (
    "runner offline",
    "waiting for a runner",
    "no runner",
    "lost communication",
    "rate limit",
    "connection reset",
    "infrastructure failure",
)
# Affirmative defect text. A bare FAILURE or TIMED_OUT is not enough: unknown
# queue failures are not deterministic, and are not retried as flakes (#5271).
_DETERMINISTIC_MARKERS = (
    "assertionerror",
    "assertion failed",
    "traceback",
    "determinism",
    "hash-seed",
    "stale generated",
    "type error",
    "syntaxerror",
    "pytest",
    "ruff",
    "lint error",
    "snapshot mismatch",
)
# Exact GitHub logins. A fragment such as "barb" inside another login is not authority.
# Shared fleet App bots and ``openbotgit`` are excluded pending their Board/Dieter
# allowlist disposition: they must not clear an explicit owner hold (#5147).
_AUTHORIZED_RETRY_LOGINS = frozenset(
    {
        "dieterolson",
        "openbot-barb",
    }
)
_RETRY_AUTHORIZED = re.compile(r"\b(?:retry|requeue) authorized\b", re.IGNORECASE)
# An owner or Barb instruction to leave the PR unarmed. A new head does not lift it.
# A status sentence that merely mentions "unarmed" is not that instruction.
# A first-person handoff disclaimer ("I do not arm this PR myself") is not that
# instruction either; _has_owner_unarmed_instruction skips those matches (#5072).
_OWNER_UNARMED = re.compile(
    r"\b(?:leave|stay|keep|remain) unarmed\b|\b(?:do not|don't|don’t) (?:requeue|arm)\b",
    re.IGNORECASE,
)
_FIRST_PERSON_SUBJECT = re.compile(
    r"(?:\bi\b|\bwe\b)(?:\s+(?:myself|ourselves|personally|just|really))*\s*$",
    re.IGNORECASE,
)
_SENTENCE_BOUNDARY = re.compile(r"[.;:\n!?]")


def _has_owner_unarmed_instruction(body: str) -> bool:
    """True when ``body`` carries an imperative owner-unarmed instruction.

    Pre: ``body`` is comment or description text.
    Post: a match governed by a first-person subject in the same sentence
    (``I do not arm ... myself``, ``I don't arm PRs``) is an author handoff
    disclaimer and does not count. A later imperative match still counts.
    """
    for match in _OWNER_UNARMED.finditer(body):
        prefix = body[max(0, match.start() - 64) : match.start()]
        same_sentence = _SENTENCE_BOUNDARY.split(prefix)[-1]
        if _FIRST_PERSON_SUBJECT.search(same_sentence):
            continue
        return True
    return False


# The owner login whose approval or unblock releases a stale hold (#4906).
_OWNER_LOGIN = "dieterolson"
_OWNER_UNBLOCK = re.compile(r"\bowner unblock approved\b", re.IGNORECASE)
# Sentinel author for the pull-request description. It can set a hold and cannot clear one.
_PR_DESCRIPTION_AUTHOR = "pr-description"
# Labels that keep a stale unarmed note or manual dequeue in force.
# ``do-not-merge`` is the canonical hold; ``needs-canonical-model`` is the local extension.
_STALE_SIGNAL_HOLD_LABELS = frozenset({MergeShepherdHoldLabel.DO_NOT_MERGE.value, "needs-canonical-model"})


def _text(value: object) -> str:
    return str(value or "").strip()


def _stamp(value: str) -> datetime | None:
    """UTC instant of an ISO-8601 stamp, or ``None`` when it cannot order events."""
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _after_head(stamp: str, head_at: str) -> bool:
    """True when ``stamp`` belongs to the current head.

    An empty head time counts every event, matching :func:`count_queue_bounces`.
    """
    if not stamp:
        return False
    if not head_at:
        return True
    return stamp > head_at


def _page_truncated(page: object) -> bool:
    """True when a GraphQL connection reports another page."""
    return isinstance(page, Mapping) and bool(page.get("hasNextPage") or page.get("hasPreviousPage"))


def _suite_nodes(before_commit: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    suites = before_commit.get("checkSuites") or {}
    raw = suites.get("nodes") if isinstance(suites, Mapping) else suites
    return [suite for suite in raw or [] if isinstance(suite, Mapping)]


def _check_nodes(suite: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    runs = suite.get("checkRuns") or {}
    raw = runs.get("nodes") if isinstance(runs, Mapping) else runs
    return [check for check in raw or [] if isinstance(check, Mapping)]


def _suite_is_merge_group(suite: Mapping[str, Any]) -> bool:
    """True for a merge_group suite. A missing workflow event is accepted.

    Pre: ``suite`` is one ``checkSuites.nodes`` element from ``OPEN_PRS_QUERY``.
    Post: ``pull_request`` and other non-merge-group events are rejected.
    """
    workflow = suite.get("workflowRun") or {}
    if not isinstance(workflow, Mapping):
        return True
    event = _text(workflow.get("event")).casefold()
    return not event or event == _MERGE_GROUP_EVENT


def _classify_check(check: Mapping[str, Any]) -> tuple[str, str] | None:
    """Classify one failed merge-group check.

    Pre: ``check`` has ``conclusion`` plus ``name`` or ``title``.
    Post: ``None`` when the check did not fail. Cancelled, startup, stale,
    timed-out, infrastructure, and positively marked conclusions are
    ``transient``. ``deterministic`` requires a ``FAILURE`` whose name, title,
    or summary contains affirmative defect text. Any other ``FAILURE`` is
    ``unknown``: it is not positively transient, so a retry of it is never
    justified.
    """
    conclusion = _text(check.get("conclusion")).casefold()
    if conclusion not in _FAILED_CONCLUSIONS:
        return None
    name = _text(check.get("name") or check.get("title")) or "unknown-check"
    blob = " ".join((name, _text(check.get("title")), _text(check.get("summary")))).casefold()
    transient = conclusion in _TRANSIENT_CONCLUSIONS or conclusion == "timed_out"
    transient = transient or any(marker in blob for marker in _TRANSIENT_MARKERS)
    if transient:
        return ("transient", name)
    if conclusion in {"failure", "failed"} and any(marker in blob for marker in _DETERMINISTIC_MARKERS):
        return ("deterministic", name)
    return ("unknown", name)


def _attempt_from_removal(event: Mapping[str, Any]) -> tuple[str, str] | None:
    """One merge-group attempt's classification and signature, or ``None``.

    Pre: ``event`` is a ``RemovedFromMergeQueueEvent`` node.
    Post: the signature is the sorted unique failed check names of the winning
    class. Deterministic names win over unknown names, which win over transient
    ones, so an unclassified failure is never retried as a flake. A bounce is
    ``transient`` only when :func:`_removal_fault`, the rule behind the stored
    receipt, confirms it; otherwise it is ``unknown``. Removals with
    no merge-group check runs return ``None`` (a bare ``CI_FAILURE`` is not
    evidence).
    """
    before = event.get("beforeCommit")
    if not isinstance(before, Mapping):
        return None
    buckets: dict[str, list[str]] = {"deterministic": [], "unknown": [], "transient": []}
    for suite in _suite_nodes(before):
        if not _suite_is_merge_group(suite):
            continue
        for check in _check_nodes(suite):
            classified = _classify_check(check)
            if classified is None:
                continue
            kind, name = classified
            buckets[kind].append(name)
    for kind in ("deterministic", "unknown", "transient"):
        if buckets[kind]:
            names = buckets[kind]
            if kind == "transient" and not _transient_confirmed(event):
                kind = "unknown"
            return (kind, "+".join(sorted(set(names))))
    return None


def _transient_confirmed(event: Mapping[str, Any]) -> bool:
    """True unless a queue bounce lacks positive evidence of a transient fault.

    Pre: ``event`` is a ``RemovedFromMergeQueueEvent`` node.
    Post: manual and non-bounce reasons stay on their existing gates. Any other
    removal needs :func:`_removal_fault` to say ``confirmed_transient``.
    """
    reason = _text(event.get("reason")).casefold()
    if not _unclassified_removal_is_an_attempt(reason):
        return True
    suites = _merge_group_suites(event)
    failed = [check for suite in suites for check in _check_nodes(suite) if _classify_check(check) is not None]
    complete = bool(suites) and not _removal_checks_truncated(event)
    return _removal_fault(reason, failed, complete=complete) == "confirmed_transient"


def _explicit_merge_group(suite: Mapping[str, Any]) -> bool:
    """True only when ``workflowRun.event`` is exactly ``merge_group``.

    Pre: ``suite`` is one ``checkSuites.nodes`` element.
    Post: a missing workflow or a ``pull_request`` event is not a merge-group suite.
    Other apps often have no workflow run; those must not count as the suite we needed.
    """
    workflow = suite.get("workflowRun") or {}
    if not isinstance(workflow, Mapping):
        return False
    return _text(workflow.get("event")).casefold() == _MERGE_GROUP_EVENT


def _check_run_page_nodes(page: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    """Return the run nodes of a well-formed page, or None for a partial payload."""
    nodes = page.get("nodes")
    return nodes if isinstance(nodes, list) and all(isinstance(run, Mapping) for run in nodes) else None


def _check_runs_truncated(suite: Mapping[str, Any]) -> bool:
    """True when this suite's check runs report more pages or a short read."""
    runs = suite.get("checkRuns")
    if not isinstance(runs, Mapping):
        return True
    if _page_truncated(runs.get("pageInfo")):
        return True
    if "totalCount" not in runs:
        return False
    info = runs.get("pageInfo")
    count = runs["totalCount"]
    nodes = _check_run_page_nodes(runs)
    return (
        not isinstance(info, Mapping)
        or info.get("hasNextPage") is not False
        or type(count) is not int
        or nodes is None
        or count != len(nodes)
    )


# One removal is fetched on its own, then suite pages are followed. Five extra
# pages is 100 further suites; anything still unread fails closed.
MAX_CHECK_SUITE_PAGES = 5


def _removal_checks_truncated(event: Mapping[str, Any]) -> bool:
    """True when this removal's merge-group checks are not fully visible.

    Pre: ``event`` is a ``RemovedFromMergeQueueEvent`` node.
    Post: a missing ``beforeCommit`` is not check evidence. A removal commit
    with no ``checkSuites`` payload is incomplete. ``checkSuites.hasNextPage``
    fails closed even when this page already shows a merge-group suite, because
    a later page can carry the deterministic run. A truncated ``checkRuns`` page
    on a merge-group suite still fails closed. ``hasPreviousPage`` does not:
    paging forward with ``after`` sets it on a complete last page.
    """
    before = event.get("beforeCommit")
    if not isinstance(before, Mapping):
        return False
    suites = before.get("checkSuites")
    if not isinstance(suites, Mapping):
        return True
    merge_group = [suite for suite in _suite_nodes(before) if _explicit_merge_group(suite)]
    if any(_check_runs_truncated(suite) for suite in merge_group):
        return True
    info = suites.get("pageInfo")
    return isinstance(info, Mapping) and bool(info.get("hasNextPage"))


def append_check_suite_page(connection: Mapping[str, Any], page: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``connection`` with ``page`` suites appended and that page's ``pageInfo``.

    Pre: both arguments are check-suite connections.
    Post: nodes already on ``connection`` stay first. The result ``pageInfo`` is
    the later page when that page has one, so a finished walk has ``hasNextPage``
    false. A page with no ``pageInfo`` keeps the prior ``pageInfo`` and adds no
    nodes, so an unread page stays fail-closed.
    """
    nodes = [suite for suite in (connection.get("nodes") or []) if isinstance(suite, Mapping)]
    raw_info = page.get("pageInfo") if isinstance(page, Mapping) else None
    if not isinstance(raw_info, Mapping):
        prior = connection.get("pageInfo")
        raw_info = prior if isinstance(prior, Mapping) else {}
    else:
        extra = page.get("nodes") if isinstance(page, Mapping) else ()
        nodes.extend(suite for suite in extra or [] if isinstance(suite, Mapping))
    info = {str(key): value for key, value in raw_info.items()}
    return {"nodes": nodes, "pageInfo": info}


def complete_check_suites(
    event: Mapping[str, Any],
    fetch_page: Callable[[str, str], Mapping[str, Any]],
    admit_page: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Follow ``checkSuites`` pages until the connection ends or the page cap.

    Pre: ``fetch_page(oid, end_cursor)`` returns one check-suite connection.
    ``admit_page``, when given, charges one page against the caller's
    budget and must return True for the fetch to be issued.
    Post: a missing cursor, a missing oid, a page with no ``pageInfo``,
    ``MAX_CHECK_SUITE_PAGES`` extra pages, or a refused budget charge
    leaves ``hasNextPage`` set so the removal fails closed.
    """
    copied = dict(event)
    before = copied.get("beforeCommit")
    if not isinstance(before, Mapping):
        return copied
    before = dict(before)
    suites = before.get("checkSuites")
    if not isinstance(suites, Mapping):
        copied["beforeCommit"] = before
        return copied
    oid = _text(before.get("oid"))
    current = dict(suites)
    for _ in range(MAX_CHECK_SUITE_PAGES):
        info = current.get("pageInfo")
        if not isinstance(info, Mapping) or not info.get("hasNextPage"):
            break
        cursor = _text(info.get("endCursor"))
        if not oid or not cursor:
            break
        if admit_page is not None and not admit_page():
            break
        page = fetch_page(oid, cursor)
        if not isinstance(page, Mapping) or not isinstance(page.get("pageInfo"), Mapping):
            break
        current = append_check_suite_page(current, page)
    before["checkSuites"] = current
    copied["beforeCommit"] = before
    return copied


# A merge-group run connection is walked per suite like the suite pages: five
# extra pages of 20 is 120 runs; anything still unread fails closed (#4817).
MAX_CHECK_RUN_PAGES = 5


def append_check_run_page(connection: Mapping[str, Any], page: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``connection`` with ``page`` runs appended and a forward-only ``pageInfo``.

    Pre: both arguments are check-run connections.
    Post: a valid page advances the connection, with earlier runs first.
    An unread page or inconsistent total leaves the prior connection intact.
    A terminal page can close a counted connection only at its advertised size.
    """
    nodes = _check_run_page_nodes(connection)
    info = page.get("pageInfo")
    extra = _check_run_page_nodes(page)
    if nodes is None or not extra or not isinstance(info, Mapping) or not isinstance(info.get("hasNextPage"), bool):
        return dict(connection)
    has_next = info["hasNextPage"]
    if "totalCount" in connection or "totalCount" in page:
        total = connection.get("totalCount")
        page_total = page.get("totalCount")
        size = len(nodes) + len(extra)
        if type(total) is not int or type(page_total) is not int or total != page_total:
            return dict(connection)
        if size > total or (size < total) != has_next:
            return dict(connection)
    return {
        **connection,
        "nodes": [*nodes, *extra],
        "pageInfo": {
            "hasNextPage": has_next,
            "endCursor": info.get("endCursor"),
            "hasPreviousPage": False,
        },
    }


def complete_check_runs(
    event: Mapping[str, Any],
    fetch_page: Callable[[str, str], Mapping[str, Any]],
    admit_page: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Follow ``checkRuns`` pages for every explicit merge-group suite.

    Pre: ``fetch_page(suite_id, end_cursor)`` returns one check-run connection
    for the global CheckSuite id. ``admit_page``, when given, charges one
    page against the caller's budget and must return True for the fetch
    to be issued.
    Post: a suite with no truncation is returned untouched, so a non-merge-group
    or already-complete suite costs no request. Missing or repeated cursors,
    unreadable pages, and a refused budget charge leave the connection
    incomplete. At most ``MAX_CHECK_RUN_PAGES`` extra fetches per suite.
    """
    copied = dict(event)
    before = copied.get("beforeCommit")
    if not isinstance(before, Mapping):
        return copied
    suites = before.get("checkSuites")
    if not isinstance(suites, Mapping):
        return copied
    new_suites: list[Any] = []
    for suite in suites.get("nodes") or []:
        if not isinstance(suite, Mapping):
            new_suites.append(suite)
            continue
        runs = suite.get("checkRuns")
        if (
            not _explicit_merge_group(suite)
            or not isinstance(runs, Mapping)
            or not _page_truncated(runs.get("pageInfo"))
        ):
            new_suites.append(suite)
            continue
        suite_id = _text(suite.get("id"))
        current = dict(runs)
        seen_cursors: set[str] = set()
        for _ in range(MAX_CHECK_RUN_PAGES):
            info = current.get("pageInfo")
            if not isinstance(info, Mapping) or not info.get("hasNextPage"):
                break
            cursor = _text(info.get("endCursor"))
            if not suite_id or not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
            if admit_page is not None and not admit_page():
                break
            page = fetch_page(suite_id, cursor)
            if not isinstance(page, Mapping):
                break
            updated_runs = append_check_run_page(current, page)
            if updated_runs == current:
                break
            current = updated_runs
        updated = dict(suite)
        updated["checkRuns"] = current
        new_suites.append(updated)
    before = dict(before)
    before["checkSuites"] = dict(suites, nodes=new_suites)
    copied["beforeCommit"] = before
    return copied


def _explicit_commitless_removal(snapshot: Mapping[str, Any], detail: Mapping[str, Any]) -> bool:
    """True when both reads say this removal had no merge-group commit.

    Pre: ``snapshot`` is one open-PR timeline node and ``detail`` is the per-PR
    removal read for the same ``createdAt``.
    Post: a missing ``beforeCommit`` key is not an explicit null, for any removal
    reason. Two present nulls count. A commit object on either side is false, so
    an unread check connection on a real commit still fails closed.
    """
    return (
        "beforeCommit" in snapshot
        and snapshot.get("beforeCommit") is None
        and "beforeCommit" in detail
        and detail.get("beforeCommit") is None
    )


def attach_removal_checks(
    node: Mapping[str, Any],
    detail_events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Copy per-PR ``checkSuites`` onto snapshot removals with the same ``createdAt``.

    Pre: ``detail_events`` are ``RemovedFromMergeQueueEvent`` nodes.
    Post: two explicit nulls preserve the absence of a merge-group commit for
    every removal reason, including ``merge_conflict``. An unread check
    connection on a real commit stays incomplete.
    """
    by_at: dict[str, Mapping[str, Any]] = {}
    for event in detail_events:
        created_at = _text(event.get("createdAt")) if isinstance(event, Mapping) else ""
        if created_at:
            by_at[created_at] = event
    copied = dict(node)
    timeline = dict(copied.get("timelineItems") or {})
    merged_events: list[Any] = []
    for event in (timeline.get("nodes") or []) if isinstance(timeline, Mapping) else []:
        if not isinstance(event, Mapping):
            merged_events.append(event)
            continue
        detail = by_at.get(_text(event.get("createdAt")))
        if detail is None:
            merged_events.append(dict(event))
            continue
        merged = dict(event)
        detail_before = detail.get("beforeCommit")
        if _explicit_commitless_removal(event, detail):
            merged_events.append(merged)
            continue
        before = dict(merged.get("beforeCommit") or {})
        if isinstance(detail_before, Mapping) and isinstance(detail_before.get("checkSuites"), Mapping):
            before["checkSuites"] = detail_before["checkSuites"]
            oid = _text(detail_before.get("oid"))
            if oid:
                before["oid"] = oid
        merged["beforeCommit"] = before
        merged_events.append(merged)
    timeline["nodes"] = merged_events
    copied["timelineItems"] = timeline
    return copied


class RemovalReceipt(NamedTuple):
    """One queue removal joined with the merge-group checks it carried (#5271).

    Pre: ``created_at`` is the removal's timeline stamp and ``reason`` is
    casefolded.
    Post: ``classification`` and ``signature`` are empty when the removal is not
    after the head commit, is manual or not a bounce, or its merge-group checks
    were read and all passed. An after-head bounce whose merge-group checks are
    missing, unfinished or not all passing is ``unknown`` with an empty
    signature. ``checks_truncated`` is
    true only for an unread check connection on a removal of the live head.
    """

    created_at: str
    reason: str
    merge_group_oid: str
    classification: str
    signature: str
    checks_truncated: bool = False


def _merge_group_checks_proven_green(event: Mapping[str, Any]) -> bool:
    """True only when every merge-group check run was read and passed.

    Pre: ``event`` is a ``RemovedFromMergeQueueEvent`` node.
    Post: a missing ``beforeCommit``, no merge-group suites, an unread or
    truncated check connection, any unfinished check (a null conclusion), and
    any non-passing conclusion are all not proof. ``neutral`` and ``skipped``
    count only alongside at least one ``success``. Green merge-group checks
    positively show that no check failed (#16080); anything less is unknown
    evidence and fails closed (#5271).
    """
    before = event.get("beforeCommit")
    if not isinstance(before, Mapping) or _removal_checks_truncated(event):
        return False
    conclusions: list[str] = []
    for suite in _suite_nodes(before):
        if not _suite_is_merge_group(suite):
            continue
        if _check_runs_truncated(suite):
            return False
        conclusions.extend(_text(check.get("conclusion")).casefold() for check in _check_nodes(suite))
    if "success" not in conclusions:
        return False
    return all(conclusion in _PASSING_CONCLUSIONS for conclusion in conclusions)


def _unclassified_removal_is_an_attempt(reason: str) -> bool:
    """True when a removal with no check evidence still counts as an attempt.

    Pre: ``reason`` is the casefolded reason of a removal after the head commit.
    Post: a manual dequeue and a reason that ends the queue episode are not
    attempts; the manual gate and the bounce counter already own them. A blank
    reason is manual: REST reports ``null`` where GraphQL reports ``manual``
    (#6012). Every other removal bounced this head with no evidence of why, so
    it is unknown evidence and fails closed (#5271).
    """
    return bool(reason) and reason not in MANUAL_REASONS and reason not in NOT_A_BOUNCE


def _removal_receipts(node: Mapping[str, Any], *, head_sha: str, head_at: str) -> tuple[RemovalReceipt, ...]:
    """Record one joined receipt per queue removal.

    Pre: ``node`` carries ``timelineItems.nodes`` in the removal-only query
    shape; ``head_sha`` and ``head_at`` identify the live head.
    Post: removals are deduplicated by ``createdAt``, the join key
    :func:`attach_removal_checks` also uses. Only a removal after the head
    commit can carry a classification or a truncation flag; an after-head
    bounce whose merge-group checks are missing, unfinished or not all passing
    is ``unknown``, not absent. The
    query window is removal-only, and a blank reason is still a removal: REST
    reports ``reason: null`` where GraphQL reports ``manual`` (#6012).
    """
    receipts: list[RemovalReceipt] = []
    seen: set[str] = set()
    for event in (node.get("timelineItems") or {}).get("nodes") or []:
        if not isinstance(event, Mapping):
            continue
        created_at = _text(event.get("createdAt"))
        if not created_at or created_at in seen:
            continue
        seen.add(created_at)
        after_head = bool(head_sha) and _after_head(created_at, head_at)
        reason = _text(event.get("reason")).casefold()
        attempt = _attempt_from_removal(event) if after_head else None
        kind, signature = attempt or ("", "")
        if after_head and not kind:
            if _unclassified_removal_is_an_attempt(reason) and not _merge_group_checks_proven_green(event):
                kind = "unknown"
        before = event.get("beforeCommit")
        receipts.append(
            RemovalReceipt(
                created_at=created_at,
                reason=reason,
                merge_group_oid=_text(before.get("oid")) if isinstance(before, Mapping) else "",
                classification=kind,
                signature=signature,
                checks_truncated=after_head and _removal_checks_truncated(event),
            )
        )
    return tuple(receipts)


def evidence_from_node(node: Mapping[str, Any]) -> dict[str, Any]:
    """Read requeue evidence from a production shepherd pull-request node.

    Pre: ``node`` is a mapping. Queue removals are ``timelineItems.nodes`` with
    ``createdAt`` and ``reason``. Merge-group checks, when GitHub has them, are
    ``beforeCommit.checkSuites`` on those events (the ``OPEN_PRS_QUERY`` shape).
    Post: ``removal_receipts`` holds one joined record per removal.
    ``merge_group_failures`` holds ``(head_sha, classification, signature)``
    for every removal after the head commit except a manual or non-bounce one:
    a bounce with no merge-group check runs is ``unknown`` with an empty
    signature, so it fails closed instead of disappearing, while a bounce whose
    merge-group checks were read and passed stays unclassified and armable.
    The head is the pull request ``headRefOid``, not the merge-group commit.
    Comment records
    keep ``(created_at, author, body)`` so a later retry note can be checked
    for an exact owner or Barb login. ``queue_history_truncated`` is true when
    another timeline page can hide a removal newer than the head commit.
    """
    commits = (node.get("commits") or {}).get("nodes") or []
    last = commits[-1] if commits and isinstance(commits[-1], Mapping) else {}
    head_at = _text((last.get("commit") or {}).get("committedDate"))
    head_sha = _text(node.get("headRefOid"))
    receipts = _removal_receipts(node, head_sha=head_sha, head_at=head_at)
    removals = [(receipt.created_at, receipt.reason) for receipt in receipts]
    failures = [(head_sha, receipt.classification, receipt.signature) for receipt in receipts if receipt.classification]
    checks_truncated = any(receipt.checks_truncated for receipt in receipts)
    for run in node.get("mergeGroupRuns") or []:
        if not isinstance(run, Mapping):
            continue
        if _text(run.get("conclusion")).casefold() not in {"failure", "failed"}:
            continue
        failures.append(
            (
                _text(run.get("headOid") or run.get("head_sha")),
                _text(run.get("classification")).casefold(),
                _text(run.get("signature")),
            )
        )
    comment_block = node.get("comments") or {}
    comments: list[tuple[str, str, str]] = []
    for comment in (comment_block.get("nodes") or []) if isinstance(comment_block, Mapping) else []:
        if not isinstance(comment, Mapping):
            continue
        created_at = _text(comment.get("createdAt"))
        body = _text(comment.get("body"))
        if created_at and body:
            comments.append((created_at, _comment_author(comment), body))
    description = _description_hold(node)
    if description is not None:
        comments.append(description)
    comments_truncated = isinstance(comment_block, Mapping) and _page_truncated(comment_block.get("pageInfo"))
    return {
        "head_committed_at": head_at,
        "removal_receipts": receipts,
        "queue_removals": tuple(removals),
        "merge_group_failures": tuple(failures),
        "comment_bodies": tuple(comments),
        "queue_history_truncated": _queue_history_hides_events_after_head(node, head_at),
        "comments_truncated": comments_truncated,
        "checks_truncated": checks_truncated,
        "owner_release_at": owner_release_at_from_node(node),
    }


def _deterministic_signatures(
    *,
    head_sha: str,
    failures: Sequence[tuple[str, str, str]],
) -> bool:
    """True when one head has the same deterministic signature at least twice.

    Pre: each failure is ``(head_sha, classification, signature)`` already limited
    to removals after the head commit.
    Post: transient signatures and a single deterministic signature do not match.
    """
    head = head_sha.casefold()
    counts: dict[str, int] = {}
    for run_head, classification, signature in failures:
        if run_head.casefold() != head or classification != "deterministic" or not signature:
            continue
        counts[signature] = counts.get(signature, 0) + 1
    return any(count >= 2 for count in counts.values())


def _head_attempts(head_sha: str, failures: Sequence[tuple[str, str, str]]) -> list[tuple[str, str]]:
    """``(classification, signature)`` of every recorded attempt on ``head_sha``.

    Pre: each failure is ``(head_sha, classification, signature)``.
    Post: attempts on another head, or with no head, are dropped. An empty
    classification is kept: a merge_group run that failed without one is
    unknown evidence, not no evidence.
    """
    head = head_sha.casefold()
    return [
        (classification, signature)
        for run_head, classification, signature in failures
        if head and run_head.casefold() == head
    ]


def _has_unknown_merge_group_failure(head_sha: str, failures: Sequence[tuple[str, str, str]]) -> bool:
    """True when an attempt at ``head_sha`` is neither deterministic nor transient.

    Pre: each failure is ``(head_sha, classification, signature)``.
    Post: an empty classification counts as unknown, so an unclassified run
    fails closed instead of being retried as a flake.
    """
    return any(
        classification not in {"deterministic", "transient"} for classification, _ in _head_attempts(head_sha, failures)
    )


def _transient_retry_unqualified(
    *,
    head_sha: str,
    failures: Sequence[tuple[str, str, str]],
    required_checks_passing: bool,
    superseding_pass_at: str,
    force_hold: bool,
) -> bool:
    """True when the one allowed same-head retry is not justified.

    Pre: the retry cap has not fired, so at most one attempt exists at
    ``head_sha``. ``required_checks_passing`` is the live head's green-check
    verdict, ``superseding_pass_at`` an independent exact-head PASS stamp, and
    ``force_hold`` a ``do-not-merge``/``needs-canonical-model`` label.
    Post: with no positively transient attempt at this head, False. Otherwise a
    retry needs all of green checks, the exact-head pass and no hold label.
    """
    if not any(classification == "transient" for classification, _ in _head_attempts(head_sha, failures)):
        return False
    return not (required_checks_passing and bool(superseding_pass_at) and not force_hold)


def _comment_author(comment: Mapping[str, Any]) -> str:
    """GitHub login from a GraphQL ``author`` or REST ``user`` object."""
    author = comment.get("author") or comment.get("user") or {}
    if isinstance(author, Mapping):
        return _text(author.get("login"))
    return ""


def _queue_history_hides_events_after_head(node: Mapping[str, Any], head_at: str) -> bool:
    """True when another timeline page may hide a removal of this head.

    Pre: ``node`` may omit ``timelineItems.pageInfo``.
    Post: a complete page is false. A truncated page is false only when its
    oldest visible event is at or before the head, so every later removal was returned.
    """
    timeline = node.get("timelineItems")
    if not isinstance(timeline, Mapping):
        return False
    page = timeline.get("pageInfo")
    if not isinstance(page, Mapping) or not (page.get("hasPreviousPage") or page.get("hasNextPage")):
        return False
    stamps = [
        _text(event.get("createdAt"))
        for event in (timeline.get("nodes") or [])
        if isinstance(event, Mapping) and _text(event.get("createdAt"))
    ]
    if not stamps or not head_at:
        return True
    return min(stamps) > head_at


def stale_hold_label_present(labels: Sequence[str]) -> bool:
    """True when a label keeps a stale unarmed note or manual dequeue in force.

    Pre: ``labels`` are GitHub label names, any case.
    Post: only ``do-not-merge`` and ``needs-canonical-model`` match.
    """
    return any(_text(label).casefold() in _STALE_SIGNAL_HOLD_LABELS for label in labels)


def _is_owner_login(login: str) -> bool:
    """True for the owner login, with or without a trailing ``[bot]`` suffix."""
    return _text(login).casefold().removesuffix("[bot]").strip() == _OWNER_LOGIN


def release_clears_incident(*, incident_at: str, release_at: str) -> bool:
    """True when ``incident_at`` is not strictly newer than ``release_at``.

    Pre: both stamps are UTC text in one sortable form; either may be empty.
    Post: an empty stamp clears nothing. Equal stamps clear, because the incident
    is not newer than the release (#4906).
    """
    return bool(incident_at) and bool(release_at) and incident_at <= release_at


def _is_ready_for_review(event: Mapping[str, Any]) -> bool:
    """True for a ready-for-review timeline event, not a queue removal."""
    typename = _text(event.get("__typename")).casefold()
    if typename == "readyforreviewevent":
        return True
    kind = _text(event.get("event") or event.get("type")).casefold().replace("-", "_")
    return kind in {"ready_for_review", "readyforreviewevent"}


def _ready_for_review_stamps(node: Mapping[str, Any]) -> list[str]:
    """Created-at stamps of ready-for-review events on ``node``.

    Pre: the production alias is ``readyForReviewEvents``. A test node may instead
    put ``ReadyForReviewEvent`` rows on ``timelineItems``.
    Post: removal events are ignored. Empty stamps are dropped.
    """
    stamps: list[str] = []
    dedicated = node.get("readyForReviewEvents") or {}
    if isinstance(dedicated, Mapping):
        for event in dedicated.get("nodes") or []:
            if isinstance(event, Mapping):
                stamp = _text(event.get("createdAt"))
                if stamp:
                    stamps.append(stamp)
    timeline = node.get("timelineItems") or {}
    if isinstance(timeline, Mapping):
        for event in timeline.get("nodes") or []:
            if isinstance(event, Mapping) and _is_ready_for_review(event):
                stamp = _text(event.get("createdAt"))
                if stamp:
                    stamps.append(stamp)
    return stamps


def owner_release_at_from_node(node: Mapping[str, Any]) -> str:
    """Latest owner approval, owner unblock, or ready-for-review stamp.

    Pre: ``node`` may omit reviews, comments, and timeline events.
    Post: only an ``APPROVED`` review or ``Owner unblock approved`` comment from
    ``dieterolson`` counts, plus any ready-for-review event. Other logins do not.
    ``""`` when none of those are dated.
    """
    stamps: list[str] = []
    reviews = node.get("reviews") or {}
    review_rows = reviews.get("nodes") if isinstance(reviews, Mapping) else []
    for review in review_rows or []:
        if not isinstance(review, Mapping):
            continue
        if _text(review.get("state")).casefold() != "approved":
            continue
        if not _is_owner_login(_comment_author(review)):
            continue
        stamp = _text(review.get("submittedAt") or review.get("createdAt"))
        if stamp:
            stamps.append(stamp)
    comment_block = node.get("comments") or {}
    comment_rows = comment_block.get("nodes") if isinstance(comment_block, Mapping) else []
    for comment in comment_rows or []:
        if not isinstance(comment, Mapping):
            continue
        if not _is_owner_login(_comment_author(comment)):
            continue
        created_at = _text(comment.get("createdAt"))
        body = _text(comment.get("body"))
        if created_at and body and _OWNER_UNBLOCK.search(body):
            stamps.append(created_at)
    stamps.extend(_ready_for_review_stamps(node))
    return max(stamps) if stamps else ""


def _description_hold(node: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """The pull-request description when it is an owner-unarmed instruction.

    Pre: ``body`` may be absent. ``lastEditedAt`` wins over ``createdAt``.
    Post: ``None`` when the text is not an unarmed instruction or has no stamp.
    The author is :data:`_PR_DESCRIPTION_AUTHOR`, so the description can set a hold
    and cannot clear one.
    """
    body = _text(node.get("body"))
    if not body or not _has_owner_unarmed_instruction(body):
        return None
    stamp = _text(node.get("lastEditedAt")) or _text(node.get("createdAt"))
    if not stamp:
        return None
    return (stamp, _PR_DESCRIPTION_AUTHOR, body)


def _authorized_retry_author(login: str) -> bool:
    """True when ``login`` is exactly the owner or Barb.

    Pre: ``login`` may be empty.
    Post: only ``dieterolson`` and ``openbot-barb`` match, after a trailing ``[bot]``
    suffix. A different login that contains one of those names does not match, and
    shared fleet App bots cannot clear an owner hold (#5147).
    """
    normalized = _text(login).casefold().removesuffix("[bot]").strip()
    return normalized in _AUTHORIZED_RETRY_LOGINS


def _owner_unarmed_active(
    comments: Sequence[tuple[str, str, str]],
    *,
    owner_release_at: str = "",
    force_hold: bool = False,
) -> bool:
    """True when an owner-unarmed instruction still blocks requeue.

    Pre: each comment is ``(created_at, author, body)``. A description hold uses
    :data:`_PR_DESCRIPTION_AUTHOR`. ``owner_release_at`` is the latest owner
    approval, owner unblock, or ready-for-review stamp, empty when there is none.
    ``force_hold`` is true when ``do-not-merge`` or ``needs-canonical-model`` is present.
    Post: a later ``retry authorized`` from an exact owner or Barb login clears the
    hold. A release stamp that is at least as new as the instruction also clears it.
    ``force_hold`` keeps the instruction in force. A newer head commit does not
    clear it. Other logins do not set or lift it.
    """
    held = False
    held_at = ""
    saw_unarmed = False
    for created_at, author, body in sorted(comments, key=lambda row: row[0]):
        if author == _PR_DESCRIPTION_AUTHOR:
            if _has_owner_unarmed_instruction(body):
                held = True
                held_at = created_at
                saw_unarmed = True
            continue
        if not _authorized_retry_author(author):
            continue
        if _RETRY_AUTHORIZED.search(body):
            held = False
            held_at = ""
        elif _has_owner_unarmed_instruction(body):
            held = True
            held_at = created_at
            saw_unarmed = True
    if force_hold and saw_unarmed:
        return True
    if not held:
        return False
    if release_clears_incident(incident_at=held_at, release_at=owner_release_at):
        return False
    return True


def _truncated_comments_may_hide_hold(
    comments: Sequence[tuple[str, str, str]],
    *,
    comments_truncated: bool,
) -> bool:
    """True when an older page could still contain an unreleased owner hold.

    Pre: ``comments`` are the newest page ``OPEN_PRS_QUERY`` returned.
    Post: a visible authorized retry is newer than every off-page comment, so
    the visible page is enough. No such retry means a missing older note could
    still be in force.
    """
    if not comments_truncated or _owner_unarmed_active(comments):
        return False
    return not any(
        _authorized_retry_author(author) and _RETRY_AUTHORIZED.search(body) for _created_at, author, body in comments
    )


def pass_supersedes_dequeue(*, dequeue_at: str, pass_at: str) -> bool:
    """True when an independent exact-head PASS postdates a manual dequeue.

    Pre: both stamps are UTC ``Z`` text; either may be empty.
    Post: an empty or equal stamp supersedes nothing, so an unread verdict never releases
    a hold (#4831).
    """
    return bool(pass_at) and bool(dequeue_at) and pass_at > dequeue_at


def _manual_dequeue_without_authorization(
    *,
    head_committed_at: str,
    removals: Sequence[tuple[str, str]],
    comments: Sequence[tuple[str, str, str]],
    superseding_pass_at: str = "",
    owner_release_at: str = "",
    force_hold: bool = False,
) -> bool:
    """True when a manual dequeue has no later release.

    Pre: each comment is ``(created_at, author, body)`` and each removal is
    ``(created_at, reason)``. ``superseding_pass_at`` is the UTC stamp of the fresh
    independent PASS at the live head, empty when the head has none.
    ``owner_release_at`` is the latest owner approval, owner unblock, or
    ready-for-review stamp. ``force_hold`` is true for ``do-not-merge`` or
    ``needs-canonical-model``.
    Post: an unauthorized later ``retry authorized`` comment leaves this True. A PASS
    recorded after the newest dequeue supersedes it (#4831), but only when the newest
    removal names its actor: an unattributed one is nobody's question to answer (#4778),
    and GitHub's blank REST ``reason`` is such a removal (#6012, RD #5032). An owner
    release that is at least as new as the dequeue also supersedes it (#4906).
    ``force_hold`` keeps the dequeue in force. A guard's own
    :data:`GUARD_DEQUEUE_MARKER` note is an audit entry, not an authorized disposition,
    so it no longer exempts the removal it accompanies. The PASS never overrules an
    owner unarmed instruction, which :func:`suppression_detail` still checks after this
    returns False.
    """
    manual_at = [
        created_at
        for created_at, reason in removals
        if _after_head(created_at, head_committed_at) and (not reason or reason in MANUAL_REASONS)
    ]
    if not manual_at:
        return False
    latest = max(manual_at)
    if force_hold:
        return True
    unattributed_at = [
        created_at for created_at, reason in removals if not reason and _after_head(created_at, head_committed_at)
    ]
    latest_unattributed = max(unattributed_at) if unattributed_at else ""
    pass_answers_removal = not (latest_unattributed and latest_unattributed >= latest)
    if pass_answers_removal and pass_supersedes_dequeue(dequeue_at=latest, pass_at=superseding_pass_at):
        return False
    if release_clears_incident(incident_at=latest, release_at=owner_release_at):
        return False
    return not any(
        created_at > latest and _authorized_retry_author(author) and _RETRY_AUTHORIZED.search(body)
        for created_at, author, body in comments
    )


def suppression_detail(
    *,
    head_sha: str,
    head_committed_at: str,
    removals: Sequence[tuple[str, str]],
    failures: Sequence[tuple[str, str, str]],
    comments: Sequence[tuple[str, str, str]],
    queue_history_truncated: bool = False,
    comments_truncated: bool = False,
    checks_truncated: bool = False,
    superseding_pass_at: str = "",
    owner_release_at: str = "",
    labels: Sequence[str] = (),
    required_checks_passing: bool = False,
) -> str:
    """Return why automatic requeue must stop, or ``""`` when it may proceed.

    Pre: ``queue_history_truncated`` comes from :func:`_queue_history_hides_events_after_head`.
    ``comments_truncated`` and ``checks_truncated`` come from connection ``pageInfo``.
    ``superseding_pass_at`` is the UTC stamp of the fresh independent PASS at ``head_sha``,
    empty when the head has none. ``owner_release_at`` is the latest owner approval,
    owner unblock, or ready-for-review stamp. ``labels`` are the PR's label names.
    ``required_checks_passing`` is true only when the live head's check rollup
    is green (the shepherd's ``checks_status``); it defaults to false so an
    unstated verdict cannot authorize a retry.
    Post: visible deterministic evidence wins. A later ``checkSuites`` page, or
    truncated check runs on a merge-group suite, then fails closed, as does a
    truncated timeline. Then an attempt that is neither deterministic nor
    positively transient (unknown fails closed), then a second attempt on the
    same head (one retry at most), then a manual dequeue. A PASS, an owner release at least
    as new as the dequeue, or an authorized retry supersedes that dequeue unless
    ``do-not-merge`` or ``needs-canonical-model`` is present. An owner-unarmed
    instruction, including one in the pull-request description, holds across a
    new head until a later authorized retry or an owner release that is at least
    as new. Those same labels keep the instruction in force. The one allowed
    transient retry also needs green required checks and an exact-head PASS.
    A truncated comment page fails closed when that instruction could be off-page.
    """
    force_hold = stale_hold_label_present(labels)
    if _deterministic_signatures(head_sha=head_sha, failures=failures):
        return "deterministic_merge_group"
    if checks_truncated:
        return "incomplete_check_page"
    if queue_history_truncated:
        return "incomplete_queue_history"
    if _has_unknown_merge_group_failure(head_sha=head_sha, failures=failures):
        return "unknown_merge_group"
    if len(_head_attempts(head_sha, failures)) >= 2:
        return "same_head_retry_cap"
    if _manual_dequeue_without_authorization(
        head_committed_at=head_committed_at,
        removals=removals,
        comments=comments,
        superseding_pass_at=superseding_pass_at,
        owner_release_at=owner_release_at,
        force_hold=force_hold,
    ):
        return "manual_dequeue"
    if _owner_unarmed_active(comments, owner_release_at=owner_release_at, force_hold=force_hold):
        return "owner_unarmed"
    if _transient_retry_unqualified(
        head_sha=head_sha,
        failures=failures,
        required_checks_passing=required_checks_passing,
        superseding_pass_at=superseding_pass_at,
        force_hold=force_hold,
    ):
        return "transient_retry_unqualified"
    if _truncated_comments_may_hide_hold(comments, comments_truncated=comments_truncated):
        return "incomplete_comment_history"
    return ""


#: Newest receipts the store keeps; one sweep sees at most 20 removals per open PR.
MAX_REMOVAL_RECEIPTS = 2_000


def _merge_group_suites(event: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    before = event.get("beforeCommit")
    return (
        [suite for suite in _suite_nodes(before) if _explicit_merge_group(suite)] if isinstance(before, Mapping) else []
    )


def _removal_fault(reason: str, failed: Sequence[Mapping[str, Any]], *, complete: bool) -> str:
    """Classify a removal without ever guessing "transient" (#5271).

    Pre: ``failed`` are the failed checks of explicit merge-group suites, and
    ``complete`` says every page of them was read.
    Post: ``confirmed_transient`` needs complete evidence and infrastructure text,
    with no defect text, on every failed check. A bare cancel or timeout, a blank
    reason, or mixed evidence is ``unknown``. This is stricter than
    :func:`_classify_check`, whose ``transient`` also means "unclassified".
    """
    if reason in MANUAL_REASONS:
        return "operator_dequeue"
    if any((_classify_check(check) or ("", ""))[0] == "deterministic" for check in failed):
        return "deterministic"
    if not reason or not complete or not failed:
        return "unknown"
    for check in failed:
        blob = " ".join(_text(check.get(key)) for key in ("name", "title", "summary")).casefold()
        if any(marker in blob for marker in _DETERMINISTIC_MARKERS):
            return "unknown"
        if not any(marker in blob for marker in _TRANSIENT_MARKERS):
            return "unknown"
    return "confirmed_transient"


def removal_receipts(repo: str, node: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One receipt per queue removal, joined to its actor, head and merge-group checks.

    Pre: ``node`` is an enriched open-PR node carrying ``number``.
    Post: receipts are oldest first and unique by ``receipt_id``. ``head_sha`` is
    empty unless the removal provably postdates the current head commit. A receipt
    is a record only: it never authorizes a retry.
    """
    number = int(node["number"])
    commits = (node.get("commits") or {}).get("nodes") or []
    last = commits[-1] if commits and isinstance(commits[-1], Mapping) else {}
    head_at = _text((last.get("commit") or {}).get("committedDate"))
    receipts: list[dict[str, Any]] = []
    for event in (node.get("timelineItems") or {}).get("nodes") or []:
        removed_at = _text(event.get("createdAt")) if isinstance(event, Mapping) else ""
        if not removed_at:
            continue
        before = event.get("beforeCommit")
        suites = _merge_group_suites(event)
        failed = [check for suite in suites for check in _check_nodes(suite) if _classify_check(check) is not None]
        complete = bool(suites) and not _removal_checks_truncated(event)
        reason = _text(event.get("reason")).casefold()
        run_ids = {(suite.get("workflowRun") or {}).get("databaseId") for suite in suites}
        receipts.append(
            {
                "receipt_id": f"{repo}#{number}@{removed_at}",
                "repo": repo,
                "pr": number,
                "removed_at": removed_at,
                "reason": reason,
                "actor": _text((event.get("actor") or {}).get("login")),
                "head_sha": _text(node.get("headRefOid")) if head_at and _after_head(removed_at, head_at) else "",
                "merge_group_sha": _text(before.get("oid")) if isinstance(before, Mapping) else "",
                "workflow_run_ids": sorted(run_id for run_id in run_ids if isinstance(run_id, int)),
                "failed_checks": [
                    {
                        "name": _text(check.get("name") or check.get("title")),
                        "conclusion": _text(check.get("conclusion")).casefold(),
                    }
                    for check in failed
                ],
                "evidence_complete": complete,
                "fault": _removal_fault(reason, failed, complete=complete),
            }
        )
    return merge_removal_receipts((), receipts)


def merge_removal_receipts(
    stored: Sequence[Mapping[str, Any]], observed: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Fold ``observed`` into ``stored``, keeping one receipt per removal.

    Pre: every row carries ``receipt_id`` and ``removed_at``.
    Post: a stored receipt is replaced only when it was incomplete and the new read
    is complete. The newest :data:`MAX_REMOVAL_RECEIPTS` remain, oldest first.
    """
    by_id: dict[str, dict[str, Any]] = {}
    for row in (*stored, *observed):
        key = str(row["receipt_id"])
        prior = by_id.get(key)
        if prior is None or (row.get("evidence_complete") and not prior.get("evidence_complete")):
            by_id[key] = dict(row)
    ordered = sorted(by_id.values(), key=lambda row: (str(row["removed_at"]), str(row["receipt_id"])))
    return ordered[-MAX_REMOVAL_RECEIPTS:]
