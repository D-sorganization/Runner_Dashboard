"""Suppress automatic requeue after deterministic merge-queue failures (#4658).

A merge_group failure leaves the PR's own checks green, so an armed PR is
pushed back into the queue. Repeated unchanged deterministic failures, and a
manual dequeue with no later retry authorization, stop that loop. A confirmed
transient fault gets one qualified same-head retry and an unknown fault gets
none (#5271). A manual dequeue that a newer independent
exact-head PASS postdates is stale and stops holding (#4831). A stale
owner-unarmed note or historical manual dequeue also stops holding when it
is not newer than the owner's approval, an owner unblock, or a
ready-for-review event, unless ``do-not-merge`` or ``needs-canonical-model``
is still on the PR (#4906).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from datetime import UTC, datetime
from typing import Any

from coordination.merge_shepherd_holds import (
    OWNER_HOLD_PHRASES,
    OWNER_HOLD_RETRY_PHRASES,
    OWNER_HOLD_UNBLOCK_PHRASES,
    MergeShepherdHoldLabel,
    ambiguous_owner_hold,
    owner_hold_matches,
    phrase_regex,
    strip_markdown_code,
)
from head_sha import head_sha_or_empty

# GitHub's dequeue reason for a failing queue check. ``failed_checks`` stays a
# generic bounce (``count_queue_bounces``) so older fixtures keep that gate.
# A CI_FAILURE reason alone is not deterministic evidence: the production query
# has to return the merge-group check runs on ``beforeCommit``.
MANUAL_REASONS = frozenset({"dequeued", "manual", "manual_dequeue", "manually_removed"})
# Removal reasons that end the queue episode instead of bouncing the PR back.
NOT_A_BOUNCE = frozenset({"merged", "already_merged", "queue_cleared", "roll_back"})
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
# Removal reasons that name a queue timeout. The merge-group run itself can time out
# after every one of its visible check runs passed, so "proven green" is no proof that
# the episode spent no attempt (#5316).
_TIMEOUT_REASONS = frozenset({"ci_timeout"})
_MERGE_GROUP_EVENT = "merge_group"
_FAILED_CONCLUSIONS = frozenset({"failure", "failed", "timed_out", "cancelled", "canceled", "startup_failure", "stale"})
_TRANSIENT_CONCLUSIONS = frozenset({"cancelled", "canceled", "startup_failure", "stale"})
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
# queue failures stay transient so a missing runner cause cannot disarm a PR.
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
_RETRY_AUTHORIZED = phrase_regex(OWNER_HOLD_RETRY_PHRASES)
#: What :func:`manual_dequeue_unreleased` accepts, for the removal note and the arm
#: refusal (#5351). The guard posts it as the shared App bot, so it must not contain a
#: ``merge_shepherd._RETRY_PHRASES`` entry: that would authorize its own removal.
MANUAL_DEQUEUE_RELEASES = (
    "The merge shepherd accepts these releases, posted after the removal: a `retry authorized` comment from "
    f"{' or '.join(sorted(_AUTHORIZED_RETRY_LOGINS))}; an approving review or an `Owner unblock approved` comment "
    "from dieterolson; a ready-for-review event; an independent exact-head approval, only when the removal records "
    "its reason; or a new head commit. A retry comment from any other login does not count."
)
# An owner or Barb instruction to leave the PR unarmed. A new head does not lift it.
# A status sentence that merely mentions "unarmed" is not that instruction.
# A first-person handoff disclaimer ("I do not arm this PR myself") is not that
# instruction either; _has_owner_unarmed_instruction skips those matches (#5072).
# The canonical phrases live in merge_shepherd_holds (#5369), which the auto-arm
# gate reads too; only the arming verbs below are requeue-local, because the
# auto-arm body check treats "Do not arm (this head)" as author boilerplate (#4931).
_OWNER_UNARMED_PHRASES: tuple[str, ...] = (
    "do not arm",
    "don't arm",
    "don’t arm",
    "do not requeue",
    "don't requeue",
    "don’t requeue",
)
_OWNER_HOLD_PHRASES: tuple[str, ...] = OWNER_HOLD_PHRASES + _OWNER_UNARMED_PHRASES
_FIRST_PERSON_SUBJECT = re.compile(
    r"(?:\bi\b|\bwe\b)(?:\s+(?:myself|ourselves|personally|just|really))*\s*$",
    re.IGNORECASE,
)
_SENTENCE_BOUNDARY = re.compile(r"[.;:\n!?]")


def _has_owner_unarmed_instruction(body: str, *, strict_directives: bool = True) -> bool:
    """True when ``body`` carries an owner-unarmed instruction.

    Pre: ``body`` is comment or description text; a description reaches this
    function already stripped of markdown code, because a code span is prose (#5108).
    Post: a match governed by a first-person subject in the same sentence
    (``I do not arm ... myself``, ``I don't arm PRs``) is an author handoff
    disclaimer and does not count. A later hold match still counts. Any canonical
    hold phrase from ``merge_shepherd_holds`` counts (#5369); pass
    ``strict_directives=False`` for owner/Barb comments so un-negated imperative
    phrases fail closed while pull-request descriptions keep the strict directive rule.
    """
    for start, phrase in owner_hold_matches(body, _OWNER_HOLD_PHRASES, strict_directives=strict_directives):
        if phrase in _OWNER_UNARMED_PHRASES:
            prefix = body[max(0, start - 64) : start]
            same_sentence = _SENTENCE_BOUNDARY.split(prefix)[-1]
            if _FIRST_PERSON_SUBJECT.search(same_sentence):
                continue
        return True
    return False


# The owner login whose approval or unblock releases a stale hold (#4906).
_OWNER_LOGIN = "dieterolson"
_OWNER_UNBLOCK = phrase_regex(OWNER_HOLD_UNBLOCK_PHRASES)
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
    timed-out, infrastructure, and unclassified conclusions are ``transient``.
    ``deterministic`` requires a ``FAILURE`` whose name, title, or summary
    contains affirmative defect text.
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
    return ("transient", name)


def _attempt_from_removal(event: Mapping[str, Any]) -> tuple[str, str] | None:
    """One merge-group attempt's classification and signature, or ``None``.

    Pre: ``event`` is a ``RemovedFromMergeQueueEvent`` node.
    Post: the signature is the sorted unique failed check names. Deterministic
    names win when an attempt has both kinds. Removals with no merge-group
    check runs return ``None`` (a bare ``CI_FAILURE`` is not evidence).
    """
    before = event.get("beforeCommit")
    if not isinstance(before, Mapping):
        return None
    deterministic: list[str] = []
    transient: list[str] = []
    for suite in _suite_nodes(before):
        if not _suite_is_merge_group(suite):
            continue
        for check in _check_nodes(suite):
            classified = _classify_check(check)
            if classified is None:
                continue
            kind, name = classified
            (deterministic if kind == "deterministic" else transient).append(name)
    names = deterministic or transient
    if not names:
        return None
    kind = "deterministic" if deterministic else "transient"
    return (kind, "+".join(sorted(set(names))))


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

#: Check pages one scan has already read, keyed by the connection they page —
#: ``(oid, cursor)`` for suites, ``(suite_id, cursor)`` for runs. A page is
#: addressed by its connection alone, so two PRs carrying the same merge-group
#: commit ask for the same page and the second read is pure waste (#5312).
CheckPageCache = MutableMapping[tuple[str, str], Mapping[str, Any]]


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
    page_cache: CheckPageCache | None = None,
) -> dict[str, Any]:
    """Follow ``checkSuites`` pages until the connection ends or the page cap.

    Pre: ``fetch_page(oid, end_cursor)`` returns one check-suite connection.
    ``admit_page``, when given, charges one page against the caller's
    budget and must return True for the fetch to be issued. ``page_cache``,
    when given, holds the pages this scan already read for a connection.
    Post: a missing cursor, a missing oid, a page with no ``pageInfo``,
    ``MAX_CHECK_SUITE_PAGES`` extra pages, or a refused budget charge
    leaves ``hasNextPage`` set so the removal fails closed. A page already
    in ``page_cache`` is appended without a fetch and without a charge, so
    a second PR reading the same commit spends nothing.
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
        key = (oid, cursor)
        page = page_cache.get(key) if page_cache is not None else None
        if page is None:
            if admit_page is not None and not admit_page():
                break
            fetched = fetch_page(oid, cursor)
            if not isinstance(fetched, Mapping) or not isinstance(fetched.get("pageInfo"), Mapping):
                break
            # Only a page with a pageInfo is a read page: caching the others
            # would let a later PR stitch an unread connection.
            if page_cache is not None:
                page_cache[key] = fetched
            page = fetched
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
    page_cache: CheckPageCache | None = None,
) -> dict[str, Any]:
    """Follow ``checkRuns`` pages for every explicit merge-group suite.

    Pre: ``fetch_page(suite_id, end_cursor)`` returns one check-run connection
    for the global CheckSuite id. ``admit_page``, when given, charges one
    page against the caller's budget and must return True for the fetch
    to be issued. ``page_cache``, when given, holds the run pages this scan
    already read for a suite connection.
    Post: a suite with no truncation is returned untouched, so a non-merge-group
    or already-complete suite costs no request. Missing or repeated cursors,
    unreadable pages, and a refused budget charge leave the connection
    incomplete. At most ``MAX_CHECK_RUN_PAGES`` extra fetches per suite, and a
    page already in ``page_cache`` costs neither a fetch nor a charge. Only a
    page carrying a ``pageInfo`` is stored, so a failed read is retried for the
    next PR sharing the suite.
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
            key = (suite_id, cursor)
            page = page_cache.get(key) if page_cache is not None else None
            if page is None:
                if admit_page is not None and not admit_page():
                    break
                fetched = fetch_page(suite_id, cursor)
                if not isinstance(fetched, Mapping):
                    break
                # Only a page with a pageInfo is a read page: the production
                # fetcher returns {} on a failed read, and caching that would
                # poison the shared suite for the rest of the scan.
                if page_cache is not None and isinstance(fetched.get("pageInfo"), Mapping):
                    page_cache[key] = fetched
                page = fetched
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


def _checks_proven_green(suites: Sequence[Mapping[str, Any]]) -> bool:
    """True when every check run of ``suites`` passed, at least one with ``success``."""
    conclusions = [_text(check.get("conclusion")).casefold() for suite in suites for check in _check_nodes(suite)]
    return "success" in conclusions and _PASSING_CONCLUSIONS.issuperset(conclusions)


def _run_token(run: Mapping[str, Any]) -> str:
    """``run:<databaseId>`` for a merge-group run that names a numeric id, else ``""``.

    Pre: ``run`` is one ``mergeGroupRuns`` row.
    Post: a row without a numeric id has no token, so it can never be joined to a
    different attempt and is always counted on its own.
    """
    database_id = run.get("databaseId")
    return f"run:{database_id}" if isinstance(database_id, int) and not isinstance(database_id, bool) else ""


def _merge_group_run_tokens(event: Mapping[str, Any]) -> tuple[str, ...]:
    """Workflow-run identities of one removal's explicit merge-group suites.

    Pre: ``event`` is a ``RemovedFromMergeQueueEvent`` node.
    Post: one token per suite that names a numeric run, oldest suite first and
    without repeats. A suite without a numeric id contributes nothing.
    """
    tokens: list[str] = []
    for suite in _merge_group_suites(event):
        workflow = suite.get("workflowRun")
        token = _run_token(workflow) if isinstance(workflow, Mapping) else ""
        if token and token not in tokens:
            tokens.append(token)
    return tuple(tokens)


def _retry_attempt(event: Mapping[str, Any]) -> tuple[str, str] | None:
    """The attempt one after-head removal spends from the same-head retry budget.

    Pre: ``event`` is a ``RemovedFromMergeQueueEvent`` node.
    Post: :func:`_removal_fault` decides, so only ``confirmed_transient`` is
    ``transient`` and a bare cancel, timeout, stale or startup failure is
    ``unknown``. Operator, blank and queue-episode reasons stay on their own
    gates. Fully read, all-passing merge-group checks are no attempt (#16080)
    unless the removal reason names a queue timeout: a timed-out merge-group run
    can leave only green check runs on ``beforeCommit``, so proven-green checks
    are no proof that the episode spent no attempt (#5316).
    """
    reason = _text(event.get("reason")).casefold()
    attempt = _attempt_from_removal(event)
    if attempt is not None and attempt[0] == "deterministic":
        return attempt
    if not reason or reason in MANUAL_REASONS | NOT_A_BOUNCE:
        return None
    suites = _merge_group_suites(event)
    failed = [check for suite in suites for check in _check_nodes(suite) if _classify_check(check) is not None]
    complete = bool(suites) and not _removal_checks_truncated(event)
    if complete and _checks_proven_green(suites) and reason not in _TIMEOUT_REASONS:
        return None
    fault = _removal_fault(reason, failed, complete=complete)
    return ("transient" if fault == "confirmed_transient" else "unknown", attempt[1] if attempt else "")


def evidence_from_node(node: Mapping[str, Any]) -> dict[str, Any]:
    """Read requeue evidence from a production shepherd pull-request node.

    Pre: ``node`` is a mapping. Queue removals are ``timelineItems.nodes`` with
    ``createdAt`` and ``reason``. Merge-group checks, when GitHub has them, are
    ``beforeCommit.checkSuites`` on those events (the ``OPEN_PRS_QUERY`` shape).
    Post: ``merge_group_failures`` holds
    ``(head_sha, classification, signature, removed_at)`` for the attempts
    :func:`_retry_attempt` finds after the head commit. Each queue attempt is
    attributed exactly once: a removal and any ``mergeGroupRuns`` row naming the
    same workflow run are one attempt, so a replayed event spends no budget
    (#5316). ``removed_at`` is the removal stamp, or ``""`` when the row names no
    removal of its own.
    ``queue_removal_actors`` holds ``(created_at, reason, actor_login)`` for every
    removal row so the planner can apply the guard's named-dequeue rule (#5668);
    GraphQL ``actor { login }`` and a REST login string are both read, verbatim.
    The head is the pull request ``headRefOid``, not the merge-group commit.
    Comment records
    keep ``(created_at, author, body)`` so a later retry note can be checked
    for an exact owner or Barb login. ``queue_history_truncated`` is true when
    another timeline page can hide a removal newer than the head commit.
    """
    commits = (node.get("commits") or {}).get("nodes") or []
    last = commits[-1] if commits and isinstance(commits[-1], Mapping) else {}
    head_at = _text((last.get("commit") or {}).get("committedDate"))
    head_sha = head_sha_or_empty(node.get("headRefOid"))
    removals: list[tuple[str, str]] = []
    removal_actors: list[tuple[str, str, str]] = []
    failures: list[tuple[str, str, str, str]] = []
    checks_truncated = False
    attributed: set[str] = set()
    for event in (node.get("timelineItems") or {}).get("nodes") or []:
        if not isinstance(event, Mapping):
            continue
        created_at = _text(event.get("createdAt"))
        reason = _text(event.get("reason")).casefold()
        actor_block = event.get("actor")
        actor_login = _text(actor_block.get("login") if isinstance(actor_block, Mapping) else actor_block)
        # The query window is removal-only, and a blank reason is still a removal:
        # REST reports ``reason: null`` where GraphQL reports ``manual`` (#6012).
        if created_at:
            removals.append((created_at, reason))
            removal_actors.append((created_at, reason, actor_login))
        if not head_sha or not _after_head(created_at, head_at):
            continue
        checks_truncated = checks_truncated or _removal_checks_truncated(event)
        attempt = _retry_attempt(event)
        attempt_id = f"removal:{created_at}"
        if attempt is None or attempt_id in attributed:
            continue
        attributed.add(attempt_id)
        attributed.update(_merge_group_run_tokens(event))
        failures.append((head_sha, attempt[0], attempt[1], created_at))
    for run in node.get("mergeGroupRuns") or []:
        if not isinstance(run, Mapping):
            continue
        if _text(run.get("conclusion")).casefold() not in {"failure", "failed"}:
            continue
        token = _run_token(run)
        if token:
            if token in attributed:
                continue
            attributed.add(token)
        failures.append(
            (
                head_sha_or_empty(run.get("headOid") or run.get("head_sha")),
                _text(run.get("classification")).casefold(),
                _text(run.get("signature")),
                _text(run.get("removed_at")),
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
        "queue_removals": tuple(removals),
        "queue_removal_actors": tuple(removal_actors),
        "merge_group_failures": tuple(failures),
        "comment_bodies": tuple(comments),
        "queue_history_truncated": _queue_history_hides_events_after_head(node, head_at),
        "comments_truncated": comments_truncated,
        "checks_truncated": checks_truncated,
        "owner_release_at": owner_release_at_from_node(node),
    }


def _deterministic_signatures(
    failures: Sequence[tuple[str, str, str, str]],
) -> bool:
    """True when one head has the same deterministic signature at least twice.

    Pre: each failure is ``(head_sha, classification, signature, removed_at)``
    already limited to attempts on this head.
    Post: transient signatures and a single deterministic signature do not match.
    """
    counts: dict[str, int] = {}
    for _run_head, classification, signature, _removed_at in failures:
        if classification != "deterministic" or not signature:
            continue
        counts[signature] = counts.get(signature, 0) + 1
    return any(count >= 2 for count in counts.values())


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
    A phrase quoted in a code span is prose, not an instruction, so the body is read
    through :func:`coordination.merge_shepherd_holds.strip_markdown_code` first (#5108).
    The author is :data:`_PR_DESCRIPTION_AUTHOR`, so the description can set a hold
    and cannot clear one.
    """
    body = _text(node.get("body"))
    if not body or not _has_owner_unarmed_instruction(strip_markdown_code(body), strict_directives=True):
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


def retry_authorized(*, author: str, body: str) -> bool:
    """True when one comment is a retry authorization the shepherd accepts.

    Pre: either argument may be empty.
    Post: needs both an exact owner or Barb login and the ``retry authorized`` or
    ``requeue authorized`` wording. Stamps are the caller's to compare.
    """
    return _authorized_retry_author(author) and bool(_RETRY_AUTHORIZED.search(body))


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
    clear it. Other logins do not set or lift it. An owner comment that hedges the
    merge decision (``maybe hold``, ``not sure we should merge yet``) holds too, so
    unclear owner intent fails closed (#5369); an explicit retry still wins. A
    description row (:data:`_PR_DESCRIPTION_AUTHOR`) is read without markdown code,
    so a body quoting the vocabulary in a code span is not a hold (#5108).
    """
    held = False
    held_at = ""
    saw_unarmed = False
    for created_at, author, body in sorted(comments, key=lambda row: row[0]):
        if author == _PR_DESCRIPTION_AUTHOR:
            if _has_owner_unarmed_instruction(strip_markdown_code(body), strict_directives=True):
                held = True
                held_at = created_at
                saw_unarmed = True
            continue
        if not _authorized_retry_author(author):
            continue
        if _RETRY_AUTHORIZED.search(body):
            held = False
            held_at = ""
        elif _has_owner_unarmed_instruction(body, strict_directives=False) or ambiguous_owner_hold(body):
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
    return not any(retry_authorized(author=author, body=body) for _created_at, author, body in comments)


def pass_supersedes_dequeue(*, dequeue_at: str, pass_at: str) -> bool:
    """True when an independent exact-head PASS postdates a manual dequeue.

    Pre: both stamps are UTC ``Z`` text; either may be empty.
    Post: an empty or equal stamp supersedes nothing, so an unread verdict never releases
    a hold (#4831).
    """
    return bool(pass_at) and bool(dequeue_at) and pass_at > dequeue_at


def _login_family(login: str) -> str:
    """One App account across API shapes: lowercased, ``[bot]`` suffix dropped."""
    return login.strip().casefold().removesuffix("[bot]").strip()


def _string_rows(rows: object, width: int, name: str) -> list[tuple[str, ...]]:
    """Rows must be a sequence of ``width``-tuples of strings (TypeError otherwise)."""
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        raise TypeError(f"{name} must be a sequence of rows, got {type(rows).__name__}")
    for row in rows:
        if not isinstance(row, tuple) or len(row) != width or not all(isinstance(v, str) for v in row):
            raise TypeError(f"each {name} row must be a {width}-tuple of strings, got {row!r}")
    return list(rows)


def pass_answers_named_dequeues(
    removals: Sequence[tuple[str, str, str]],
    passes: Sequence[tuple[str, str]],
) -> bool:
    """True when the fresh eligible PASSes answer every named manual dequeue (#5668).

    Pre: ``removals`` are ``(created_at, reason, actor)`` timeline rows and ``passes`` are
    fresh independent ``(reviewer_login, pass_at)`` approves. Post: mirrors
    ``automerge_guard._passes_answer_named_dequeues`` (#4972) so the planner never arms a
    head the guard refuses. Malformed rows raise TypeError; bad ordering stamps ValueError.
    """
    pass_rows = _string_rows(passes, 2, "pass")
    removal_rows = _string_rows(removals, 3, "removal")
    stamps_by_family: dict[str, list[datetime]] = {}
    for login, stamp_text in pass_rows:
        stamp = _stamp(stamp_text)
        if stamp is None:
            raise ValueError(f"pass stamp is not an ISO-8601 UTC instant: {stamp_text!r}")
        family = _login_family(login)
        if family:
            stamps_by_family.setdefault(family, []).append(stamp)
    if not stamps_by_family:
        return True
    all_stamps = [stamp for stamps in stamps_by_family.values() for stamp in stamps]
    for created_at, reason, actor_login in removal_rows:
        reason_key = reason.strip().casefold()
        if not reason_key:
            return False
        if reason_key not in MANUAL_REASONS:
            continue
        dequeued_at = _stamp(created_at)
        if dequeued_at is None:
            raise ValueError(f"removal stamp is not an ISO-8601 UTC instant: {created_at!r}")
        actor = _login_family(actor_login)
        candidates = stamps_by_family.get(actor, []) if actor else all_stamps
        if not candidates or not any(stamp > dequeued_at for stamp in candidates):
            return False
    return True


def manual_dequeue_unreleased(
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
        created_at > latest and retry_authorized(author=author, body=body) for created_at, author, body in comments
    )


def suppression_detail(
    *,
    head_sha: str,
    head_committed_at: str,
    removals: Sequence[tuple[str, str]],
    failures: Sequence[tuple[str, str, str, str]],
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

    Pre: ``failures`` are ``(head_sha, classification, signature, removed_at)``
    attempts, ``removed_at`` empty when the row names no removal of its own.
    ``queue_history_truncated`` comes from :func:`_queue_history_hides_events_after_head`.
    ``comments_truncated`` and ``checks_truncated`` come from connection ``pageInfo``.
    ``superseding_pass_at`` is the UTC stamp of the fresh independent PASS at ``head_sha``,
    empty when the head has none. ``owner_release_at`` is the latest owner approval,
    owner unblock, or ready-for-review stamp. ``labels`` are the PR's label names.
    ``required_checks_passing`` is the live head's green-check verdict.
    Post: visible deterministic evidence wins. A later ``checkSuites`` page, or
    truncated check runs on a merge-group suite, then fails closed. Then a
    truncated timeline, then an attempt on this head that is neither
    deterministic nor transient, then a second attempt, then a manual dequeue. A PASS, an owner release at least
    as new as the dequeue, or an authorized retry supersedes that dequeue unless
    ``do-not-merge`` or ``needs-canonical-model`` is present. An owner-unarmed
    instruction, including one in the pull-request description, holds across a
    new head until a later authorized retry or an owner release that is at least
    as new. Those same labels keep the instruction in force. The one transient
    retry also needs green required checks, no hold label, and a PASS recorded
    after the newest transient removal, so a pre-removal snapshot verdict cannot
    qualify the requeue it never saw (#5316). An attempt whose removal stamp is
    missing or unreadable cannot prove that freshness and refuses.
    A truncated comment page fails closed when that instruction could be off-page.
    """
    force_hold = stale_hold_label_present(labels)
    head = head_sha_or_empty(head_sha)
    at_head = [row for row in failures if head and head_sha_or_empty(row[0]) == head]
    if _deterministic_signatures(at_head):
        return "deterministic_merge_group"
    if checks_truncated:
        return "incomplete_check_page"
    if queue_history_truncated:
        return "incomplete_queue_history"
    attempts = [row[1] for row in at_head]
    if any(kind not in {"deterministic", "transient"} for kind in attempts):
        return "unknown_merge_group"
    if len(attempts) >= 2:
        return "same_head_retry_cap"
    if manual_dequeue_unreleased(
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
    if "transient" in attempts:
        removed_at = [row[3] for row in at_head if row[1] == "transient"]
        provable = bool(removed_at) and all(_stamp(stamp) is not None for stamp in removed_at)
        newest = max(removed_at) if provable else ""
        fresh_pass = provable and pass_supersedes_dequeue(dequeue_at=newest, pass_at=superseding_pass_at)
        if force_hold or not (required_checks_passing and fresh_pass):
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
                "head_sha": head_sha_or_empty(node.get("headRefOid"))
                if head_at and _after_head(removed_at, head_at)
                else "",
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
