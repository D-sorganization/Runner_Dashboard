"""Drain-aware merge shepherd eligibility evaluator (#3932 slice 1)."""

from __future__ import annotations

import enum
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from coordination.merge_shepherd_carry_forward import fix_pass_decision, fix_pass_escalation_notice
from coordination.merge_shepherd_exact_head import (
    DEFAULT_REVIEW_PASS_TTL_HOURS,
    HeadReviewPass,
    fresh_approve_passes,
    latest_approve_stamp,
    pass_at_head,
    shepherd_arm_eligibility,
)
from coordination.merge_shepherd_holds import (
    MERGE_SHEPHERD_HOLD_LABELS,
    label_is_merge_shepherd_hold,
    pr_title_indicates_hold,
)
from coordination.merge_shepherd_low_risk import DEFAULT_LOW_RISK_LINE_CAP
from coordination.merge_shepherd_requeue import (
    NOT_A_BOUNCE,
    pass_answers_named_dequeues,
    pass_supersedes_dequeue,
    release_clears_incident,
    retry_authorized,
    suppression_detail,
)
from head_sha import REVIEW_PIN, head_sha_or_empty


class _StrEnum(str, enum.Enum):  # noqa: UP042
    """Python 3.10 compatible StrEnum helper."""

    pass


logger = logging.getLogger(__name__)

MERGE_QUEUE_REPOS = frozenset({"runner_dashboard", "repository_management", "gasification_model", "rd", "rm", "gm"})
HOLD_LABELS = MERGE_SHEPHERD_HOLD_LABELS
#: Merge-queue ejections of one head after which the shepherd stops arming it (#3932).
BOUNCE_LIMIT = 2
#: Timeline reasons that mean a person pulled the PR out of the queue.
_MANUAL_DEQUEUE_REASONS = frozenset({"dequeued", "manual", "manual_dequeue", "manually_removed"})
#: Owner, or Barb writing through the fleet App (RM #2376). Other agents cannot lift a hold.
#: Stored without ``[bot]``: GraphQL omits the suffix REST adds (see ``_comment_login``).
_RETRY_AUTHORIZERS = frozenset({"dieterolson", "d-sorggeneralagent"})
_RETRY_PHRASES = (
    "authorized retry",
    "re-queue authorized",
    "requeue authorized",
    "transient failure verified",
)
_MANUAL_COMMENT_PHRASES = (
    "dequeued and disarmed",
    "dequeued, disarmed",
    "manual dequeue",
)
#: A verdict line of its own, as reviewers post it. At most three leading spaces.
#: A four-space indent is a markdown code block and does not match. Blockquotes
#: and inline mentions do not match. Fenced blocks are removed before matching.
_PASS_VERDICT_LINE = re.compile(rf"^[ \t]{{0,3}}verdict:[ \t]*pass[ \t]*@({REVIEW_PIN})", re.MULTILINE)
_MARKDOWN_FENCE_LINE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_UNARMED_PHRASES = (
    "not armed; not merged",
    "unarmed per owner direction",
    "deliberately unarmed",
)


class ShepherdAction(_StrEnum):
    AUTO_ARM = "auto_arm"
    DISARM = "disarm"
    UPDATE_BRANCH = "update_branch"
    SKIP = "skip"


class IneligibleReason(_StrEnum):
    NOT_OPEN = "not_open"
    DRAFT = "draft"
    CONFLICT = "conflict"
    HELD = "held"
    DRAINED = "drained"
    BOUNCE_LIMIT = "bounce_limit"
    RETRY_SUPPRESSED = "retry_suppressed"
    ALREADY_QUEUED = "already_queued"
    ALREADY_ARMED = "already_armed"
    CHECKS_FAILED = "checks_failed"
    CHECKS_PENDING = "checks_pending"
    NO_EXACT_HEAD_PASS = "no_exact_head_pass"
    DETERMINISTIC_REQUEUE = "deterministic_requeue"
    MANUAL_DEQUEUE = "manual_dequeue"
    INCOMPLETE_QUEUE_HISTORY = "incomplete_queue_history"
    OWNER_UNARMED = "owner_unarmed"
    INCOMPLETE_COMMENT_HISTORY = "incomplete_comment_history"
    INCOMPLETE_CHECK_PAGE = "incomplete_check_page"
    FIX_PASS_CAP = "fix_pass_cap"


_UNARMED_HOLD_REASONS = {
    "manual_dequeue": IneligibleReason.MANUAL_DEQUEUE,
    "incomplete_queue_history": IneligibleReason.INCOMPLETE_QUEUE_HISTORY,
    "owner_unarmed": IneligibleReason.OWNER_UNARMED,
    "incomplete_comment_history": IneligibleReason.INCOMPLETE_COMMENT_HISTORY,
    "incomplete_check_page": IneligibleReason.INCOMPLETE_CHECK_PAGE,
    # #5271: an unknown queue fault and an exhausted same-head retry are not
    # retry-suppressed by a person, so they carry the generic retry reason.
    "unknown_merge_group": IneligibleReason.RETRY_SUPPRESSED,
    "same_head_retry_cap": IneligibleReason.RETRY_SUPPRESSED,
    "transient_retry_unqualified": IneligibleReason.RETRY_SUPPRESSED,
}


@dataclass(frozen=True)
class PRCandidate:
    repo: str
    pr_number: int
    title: str = ""
    state: str = "OPEN"
    is_draft: bool = False
    mergeable: str = "MERGEABLE"
    is_behind: bool = False
    checks_status: str = "SUCCESS"
    labels: tuple[str, ...] = ()
    is_queued: bool = False
    auto_merge_enabled: bool = False
    bounces: int = 0
    is_drained: bool = False
    is_exempt: bool = False
    has_priority: bool = False
    head_sha: str = ""
    review_passes: tuple[HeadReviewPass, ...] = ()
    review_decision: str = ""
    file_paths: tuple[str, ...] = ()
    additions: int = 0
    deletions: int = 0
    line_cap: int = 0
    files_complete: bool = True
    review_pass_ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS
    #: WP7 (#5043, #5100): author provider/model/login and the distinct-family approval quorum (1 = off).
    author_provider: str = ""
    author_model: str = ""
    author_login: str = ""
    family_quorum: int = 1
    head_committed_at: str = ""
    queue_removals: tuple[tuple[str, str], ...] = ()
    #: ``(head_sha, classification, signature, removed_at)`` per spent retry attempt (#5316).
    merge_group_failures: tuple[tuple[str, str, str, str], ...] = ()
    comment_bodies: tuple[tuple[str, str, str], ...] = ()
    queue_history_truncated: bool = False
    comments_truncated: bool = False
    checks_truncated: bool = False
    failed_fix_passes: int = 0
    retry_suppressed: bool = False
    retry_suppressed_detail: str = ""
    now: datetime | None = None
    owner_release_at: str = ""
    hub_hold_reason: str = ""
    #: Removal-actor-qualified supersession stamp (#5668); ``None`` derives it from ``review_passes``.
    superseding_pass_at: str | None = None


@dataclass(frozen=True)
class ShepherdDecision:
    action: ShepherdAction
    pr_number: int
    repo: str
    merge_flag: str | None = None
    reason: IneligibleReason | None = None
    detail: str = ""
    priority: bool = False
    escalation: str = ""


def _fix_pass_capped(failed_fix_passes: int) -> bool:
    """True when the open cycle has used its one fix pass and still has no fresh PASS."""
    if failed_fix_passes < 0:
        return True
    return fix_pass_decision(failed_fix_passes=failed_fix_passes) == "escalate"


def _fix_pass_cap_decision(candidate: PRCandidate, *, priority: bool) -> ShepherdDecision:
    """Skip auto-arm and carry the Barb escalation notice for a capped cycle."""
    sha = str(candidate.head_sha or "").strip() or "unknown"
    notice = fix_pass_escalation_notice(
        repo=candidate.repo,
        pr=candidate.pr_number,
        failed_fix_passes=max(candidate.failed_fix_passes, 1),
        head_sha=sha,
    )
    return ShepherdDecision(
        ShepherdAction.SKIP,
        candidate.pr_number,
        candidate.repo,
        reason=IneligibleReason.FIX_PASS_CAP,
        detail=notice,
        priority=priority,
        escalation=notice,
    )


def _normalize_repo_name(repo: str) -> str:
    return str(repo).strip().split("/")[-1].casefold().replace("-", "_")


def get_auto_merge_flag(repo: str) -> str:
    """Return plain --auto for merge queue repos (RD/RM/GM), else --auto --squash."""
    return "--auto" if _normalize_repo_name(repo) in MERGE_QUEUE_REPOS else "--auto --squash"


def count_queue_bounces(node: Mapping[str, Any]) -> int:
    """Count merge-queue ejections of the PR's current head (#4249 B-04).

    Pre: ``node`` is a GraphQL pull-request node carrying
    ``timelineItems.nodes[{createdAt, reason}]`` (``RemovedFromMergeQueueEvent``) and
    ``commits.nodes[-1].commit.committedDate``.
    Post: ejections at or before the head commit time belong to an older head and are
    not counted, so a new push clears the count. With no head commit time every
    ejection counts (fail closed). A reason in ``NOT_A_BOUNCE`` never counts.
    Manual removals never spend the failed-build budget (#4852). Their separate
    manual-dequeue gate still requires a guard audit note or superseding PASS;
    losing an older audit comment must not turn a guard action into a CI failure.
    """
    events = (node.get("timelineItems") or {}).get("nodes") or []
    commits = (node.get("commits") or {}).get("nodes") or []
    last = commits[-1] if commits and isinstance(commits[-1], Mapping) else {}
    head_at = str((last.get("commit") or {}).get("committedDate") or "")
    bounces = 0
    for event in events:
        if not isinstance(event, Mapping) or not event.get("createdAt"):
            continue
        if str(event.get("reason") or "").casefold() in NOT_A_BOUNCE:
            continue
        if head_at and str(event["createdAt"]) <= head_at:
            continue
        reason = str(event.get("reason") or "").casefold()
        if reason in _MANUAL_DEQUEUE_REASONS:
            continue
        bounces += 1
    return bounces


def same_head_ejection_stop(
    timeline_events: Sequence[Mapping[str, Any]],
    comments: Sequence[Mapping[str, Any]],
    *,
    head_committed_at: str = "",
    ejections_cap: int = BOUNCE_LIMIT,
) -> str:
    """Return ``ejection_cap_unchanged_head`` once this head spent its bounce budget (#4976).

    Pre: ``timeline_events`` are queue timeline rows carrying ``createdAt`` and
    ``reason`` (REST shape; a missing reason is not an ejection); ``comments`` are
    the PR's comment rows. ``head_committed_at`` is the GitHub-side arrival of the
    unchanged head; empty counts every ejection (fail closed, as in
    :func:`count_queue_bounces`).
    Post: manual dequeues and :data:`NOT_A_BOUNCE` reasons never spend the budget;
    any other removal of this head does. An ``authorized retry`` from
    :data:`_RETRY_AUTHORIZERS` after the newest counted ejection lifts the stop;
    a new push lifts it because older events stop matching the head. A review
    PASS lifts nothing here — the PASS is what re-triggers the arm in the
    ejection loop this rule exists to break.
    """
    comment_rows: list[tuple[str, str, str]] = []
    for comment in comments or []:
        if not isinstance(comment, Mapping):
            continue
        created_at = str(comment.get("createdAt") or comment.get("created_at") or "")
        body_lower = str(comment.get("body") or "").lower()
        if created_at and body_lower:
            comment_rows.append((created_at, body_lower, _comment_login(comment)))
    ejected_at = [
        created_at
        for created_at, reason in (
            (str(event.get("createdAt") or ""), str(event.get("reason") or "").casefold())
            for event in timeline_events
            if isinstance(event, Mapping)
        )
        if created_at
        and reason
        and reason not in NOT_A_BOUNCE
        and reason not in _MANUAL_DEQUEUE_REASONS
        and _on_current_head(created_at, head_committed_at)
    ]
    if len(ejected_at) < max(1, int(ejections_cap)):
        return ""
    latest = max(ejected_at)
    for created_at, body_lower, login in comment_rows:
        if login not in _RETRY_AUTHORIZERS:
            continue
        if not any(phrase in body_lower for phrase in _RETRY_PHRASES):
            continue
        if created_at > latest:
            return ""
    return "ejection_cap_unchanged_head"


_MERGE_QUEUE_BOT = "github-merge-queue"


def _queue_removal_row(event: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one GraphQL or REST queue-removal row to the guard shape (#5012).

    Pre: ``event`` is a ``RemovedFromMergeQueueEvent`` node (``actor`` is an object)
    or a REST timeline row (``actor`` is a login string).
    Post: ``event`` is literally ``removed_from_merge_queue`` and ``actor`` is a
    casefolded bare login, so both surfaces compare equal. Missing fields stay empty
    and are rejected downstream rather than counted as an ejection.
    """
    actor = event.get("actor")
    login = actor.get("login") if isinstance(actor, Mapping) else actor
    return {
        "createdAt": str(event.get("createdAt") or ""),
        "event": "removed_from_merge_queue",
        "reason": str(event.get("reason") or ""),
        "actor": str(login or "").strip().casefold().removesuffix("[bot]").strip(),
    }


def bot_queue_ejections(
    timeline_events: Sequence[Mapping[str, Any]],
    *,
    head_committed_at: str = "",
) -> tuple[dict[str, Any], ...]:
    """Merge-queue-bot removals of the unchanged head, oldest first (#5012).

    Pre: ``timeline_events`` are removal rows from either API surface.
    Post: manual dequeues, :data:`NOT_A_BOUNCE` reasons and ejections at or before
    ``head_committed_at`` are excluded, mirroring :func:`same_head_ejection_stop`.
    A human dequeue is not returned even though it removed the same head.
    """
    rows = [
        row
        for row in (_queue_removal_row(event) for event in timeline_events if isinstance(event, Mapping))
        if row["event"] == "removed_from_merge_queue"
        and row["actor"] == _MERGE_QUEUE_BOT
        and row["createdAt"]
        and row["reason"].casefold() not in NOT_A_BOUNCE
        and row["reason"].casefold() not in _MANUAL_DEQUEUE_REASONS
        and _on_current_head(row["createdAt"], head_committed_at)
    ]
    return tuple(sorted(rows, key=lambda row: row["createdAt"]))


def latest_bot_ejection(
    timeline_events: Sequence[Mapping[str, Any]],
    *,
    head_committed_at: str = "",
) -> Mapping[str, Any] | None:
    """The newest counted bot ejection of this head, or ``None`` (#5012)."""
    rows = bot_queue_ejections(timeline_events, head_committed_at=head_committed_at)
    return rows[-1] if rows else None


def same_head_bot_ejection_stop(
    timeline_events: Sequence[Mapping[str, Any]],
    comments: Sequence[Mapping[str, Any]],
    *,
    head_committed_at: str = "",
) -> str:
    """Return ``ejection_cap_unchanged_head`` after ONE bot ejection of this head (#5012).

    Pre: ``timeline_events`` are GraphQL ``RemovedFromMergeQueueEvent`` nodes or
    REST removal rows; ``comments`` carry the PR's retry history.
    Post: only a ``github-merge-queue`` ejection of the current head counts, and a
    single one exhausts the budget: re-arming into the queue that just rejected the
    unchanged head is the loop this rule exists to break. Owner retry authorisation
    and new-push clearing are inherited unchanged from
    :func:`same_head_ejection_stop`.
    """
    rows = bot_queue_ejections(timeline_events, head_committed_at=head_committed_at)
    if not rows:
        return ""
    return same_head_ejection_stop(
        rows,
        comments,
        head_committed_at=head_committed_at,
        ejections_cap=1,
    )


def _comment_triples_from_mappings(
    comments: Sequence[Mapping[str, Any]] | None,
) -> tuple[tuple[str, str, str], ...]:
    """``(created_at, author, body)`` from GraphQL ``author`` or REST ``user`` comments."""
    rows: list[tuple[str, str, str]] = []
    for comment in comments or []:
        if not isinstance(comment, Mapping):
            continue
        created_at = str(comment.get("createdAt") or comment.get("created_at") or "")
        body = str(comment.get("body") or "")
        author = comment.get("author") or comment.get("user") or {}
        login = str(author.get("login") or "") if isinstance(author, Mapping) else ""
        if created_at and body:
            rows.append((created_at, login, body))
    return tuple(rows)


def _comment_triples(node: Mapping[str, Any]) -> tuple[tuple[str, str, str], ...]:
    """``(created_at, author, body)`` rows from a pull-request node's comments."""
    block = node.get("comments") or {}
    raw = block.get("nodes") if isinstance(block, Mapping) else block
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    return _comment_triples_from_mappings([item for item in raw if isinstance(item, Mapping)])


def _on_current_head(created_at: str, head_committed_at: str) -> bool:
    """True when a stamp is missing or newer than the current head commit."""
    if head_committed_at and created_at and created_at <= head_committed_at:
        return False
    return True


def _comment_login(comment: Mapping[str, Any]) -> str:
    """Casefolded author login without the ``[bot]`` suffix.

    Post: GraphQL ``d-sorggeneralagent`` and REST ``d-sorggeneralagent[bot]`` are equal.
    """
    author = comment.get("author") or {}
    login = author.get("login") if isinstance(author, Mapping) else author
    return str(login or "").strip().casefold().removesuffix("[bot]").strip()


def _body_outside_markdown_fences(body: str) -> str:
    """Drop fenced code so a quoted PASS line is not a verdict.

    Pre: ``body`` is the comment text. An unclosed fence hides every later line.
    Post: fence openers, their contents, and closers are gone. A closer must use
    the same marker, be at least as long as the opener, and carry no info string.
    """
    kept: list[str] = []
    opener: str | None = None
    for line in body.splitlines():
        match = _MARKDOWN_FENCE_LINE.match(line)
        if opener is None:
            if match is None:
                kept.append(line)
            else:
                opener = match.group(1)
            continue
        if (
            match is not None
            and match.group(1)[0] == opener[0]
            and len(match.group(1)) >= len(opener)
            and not match.group(2).strip()
        ):
            opener = None
    return "\n".join(kept)


def _is_pass_verdict_at_head(body_lower: str, head_sha: str) -> bool:
    """True when a comment is itself a PASS verdict for the current head.

    Pre: ``body_lower`` is lowercased; ``head_sha`` is the full head pin.
    Post: an unknown or short head, a PASS for another commit, a fenced or
    four-space-indented PASS, and FIX-NEEDED all answer False, so the
    manual-dequeue hold fails closed. A pin matches only when it is a prefix
    of the full head.
    """
    head = head_sha_or_empty(head_sha)
    if not head:
        return False
    visible = _body_outside_markdown_fences(body_lower)
    return any(head.startswith(pin) for pin in _PASS_VERDICT_LINE.findall(visible))


def _is_removal_event(event: Mapping[str, Any]) -> bool:
    """True when a timeline row reports a pull out of the merge queue.

    Pre: ``event`` is one timeline row. REST rows carry an ``event`` column from
    ``automerge_guard._REQUEUE_TIMELINE_JQ``; the shepherd's GraphQL selection is
    removal-only (``merge_shepherd_requeue.evidence_from_node``), so a row with no
    type marker is a removal (RD #5032).
    Post: ``added_to_merge_queue`` and any other typed row answer False; a marker
    that names ``removed_from_merge_queue`` in snake or camel case answers True.
    """
    marker = str(event.get("event") or event.get("__typename") or "").casefold()
    if not marker:
        return True
    return "removedfrommergequeue" in re.sub(r"[^a-z]", "", marker)


def has_deterministic_failure_or_unauthorized_requeue(
    timeline_events: Sequence[Mapping[str, Any]],
    comments: Sequence[Mapping[str, Any]],
    *,
    head_sha: str,
    head_committed_at: str = "",
    superseding_pass_at: str = "",
    owner_release_at: str = "",
    force_hold: bool = False,
) -> tuple[bool, str]:
    """Detect repeated deterministic failure, manual dequeue, or unarmed notes on an unchanged head (#4658).

    Suppression stands unless the owner or Barb authorizes a retry after the latest incident.
    A timeline dequeue is itself a manual dequeue. Comment phrases such as "deterministic failure"
    count only when they also name this head. ``superseding_pass_at`` is the UTC stamp of the
    fresh independent PASS at this head; when it postdates the newest dequeue the manual hold is
    stale and lifts, while an unarmed instruction or a deterministic failure keeps holding (#4831).
    A removal row counts even when REST returned a blank ``reason``, and a guard-hygiene
    marker note no longer exempts one: admission needs a newer commit, an attributed-PASS
    release, an owner release, or an authorized retry (RD #5032). An unattributed removal
    is nobody's question to answer, so no PASS releases it (#4778).
    ``owner_release_at`` is the latest owner approval, owner unblock, or ready-for-review stamp.
    When it is at least as new as a manual dequeue or unarmed note, that hold lifts (#4906).
    ``force_hold`` keeps both when ``do-not-merge`` or ``needs-canonical-model`` is present.
    """
    head_key = head_sha_or_empty(head_sha)
    # Validation bounds what a head may grant (a PASS lift), not what it keeps held: an
    # unparseable head still anchors a hold, so it cannot silently open an arm (#4784).
    head_prefix = (head_key or str(head_sha or "").strip().lower())[:7]
    manual_dequeue = False
    unarmed_direction = False
    deterministic_fail = False
    incident_at: list[str] = []
    manual_at: list[str] = []
    unattributed_at: list[str] = []
    unarmed_at: list[str] = []
    comment_rows: list[tuple[str, str, str]] = []

    for event in timeline_events:
        if not isinstance(event, Mapping):
            continue
        if not _is_removal_event(event):
            continue
        created_at = str(event.get("createdAt") or "")
        if not _on_current_head(created_at, head_committed_at):
            continue
        reason = str(event.get("reason") or "").casefold()
        if reason in NOT_A_BOUNCE:
            continue
        if created_at:
            incident_at.append(created_at)
        # A blank reason is an unattributed manual dequeue: REST reports ``reason:
        # null`` where GraphQL reports ``manual`` (#6012, RD #5032), and a guard's
        # own audit note is not an authorized disposition, so it cannot launder one.
        if not reason or reason in _MANUAL_DEQUEUE_REASONS:
            manual_dequeue = True
            if created_at:
                manual_at.append(created_at)
                if not reason:
                    unattributed_at.append(created_at)

    for comment in comments:
        if not isinstance(comment, Mapping):
            continue
        created_at = str(comment.get("createdAt") or "")
        if not _on_current_head(created_at, head_committed_at):
            continue
        body_lower = str(comment.get("body") or "").lower()
        comment_rows.append((created_at, body_lower, _comment_login(comment)))
        # A PASS at this head that recounts an earlier dequeue is not a new one (UD #16107).
        if any(phrase in body_lower for phrase in _MANUAL_COMMENT_PHRASES) and not _is_pass_verdict_at_head(
            body_lower, head_key
        ):
            manual_dequeue = True
            if created_at:
                incident_at.append(created_at)
                manual_at.append(created_at)
        if any(phrase in body_lower for phrase in _UNARMED_PHRASES):
            unarmed_direction = True
            if created_at:
                incident_at.append(created_at)
                unarmed_at.append(created_at)
        names_this_head = bool(head_prefix and head_prefix in body_lower)
        if names_this_head and (
            "deterministic failure" in body_lower
            or "determinism failure" in body_lower
            or "stale generated" in body_lower
            or "merge_group twice" in body_lower
        ):
            deterministic_fail = True
            if created_at:
                incident_at.append(created_at)

    latest = max(incident_at) if incident_at else ""
    auth_after_incident = False
    if latest:
        for created_at, body_lower, login in comment_rows:
            fleet_retry = login in _RETRY_AUTHORIZERS and any(phrase in body_lower for phrase in _RETRY_PHRASES)
            if not fleet_retry and not retry_authorized(author=login, body=body_lower):
                continue
            if created_at > latest:
                auth_after_incident = True
                break

    if auth_after_incident and not force_hold:
        return False, ""
    latest_unarmed = max(unarmed_at) if unarmed_at else ""
    if unarmed_direction and (
        force_hold or not release_clears_incident(incident_at=latest_unarmed, release_at=owner_release_at)
    ):
        return True, "unarmed_owner_direction"
    if deterministic_fail:
        return True, "deterministic_failure_unchanged_head"
    latest_manual = max(manual_at) if manual_at else ""
    latest_unattributed = max(unattributed_at) if unattributed_at else ""
    pass_answers_removal = not (latest_unattributed and latest_unattributed >= latest_manual)
    manual_released = not force_hold and (
        (pass_answers_removal and pass_supersedes_dequeue(dequeue_at=latest_manual, pass_at=superseding_pass_at))
        or release_clears_incident(incident_at=latest_manual, release_at=owner_release_at)
    )
    if manual_dequeue and not manual_released:
        return True, "manual_dequeue_without_authorization"
    return False, ""


def is_pr_held(labels: Sequence[str] = (), title: str = "") -> bool:
    """Check if PR is marked with a hold via label or title indicator."""
    return any(label_is_merge_shepherd_hold(lbl) for lbl in labels) or pr_title_indicates_hold(title)


def qualifying_superseding_pass(
    passes: Sequence[HeadReviewPass],
    *,
    pr: int,
    head_sha: str,
    removal_actors: Sequence[tuple[str, str, str]],
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_REVIEW_PASS_TTL_HOURS,
) -> str:
    """Newest fresh approve stamp, blanked when it cannot answer the named dequeues (#5668).

    Post: ``""`` when no fresh approve binds this head, or when the fresh approve logins
    do not answer every named manual dequeue under the guard's rule
    (:func:`pass_answers_named_dequeues`); otherwise the newest fresh approve stamp.
    """
    stamp = latest_approve_stamp(passes, pr=pr, head_sha=head_sha, now=now, ttl_hours=ttl_hours)
    if not stamp:
        return ""
    fresh = fresh_approve_passes(passes, pr=pr, head_sha=head_sha, now=now, ttl_hours=ttl_hours)
    if not pass_answers_named_dequeues(removal_actors, fresh):
        return ""
    return stamp


def requeue_suppression(candidate: PRCandidate) -> str:
    """Why this head must not be requeued, or ``""`` when requeue is still allowed."""
    stamp = candidate.superseding_pass_at
    if stamp is None:
        stamp = latest_approve_stamp(
            candidate.review_passes,
            pr=candidate.pr_number,
            head_sha=candidate.head_sha,
            now=candidate.now,
            ttl_hours=candidate.review_pass_ttl_hours,
        )
    elif not isinstance(stamp, str):
        raise TypeError(f"superseding_pass_at must be a string or None, got {type(stamp).__name__}")
    return suppression_detail(
        head_sha=candidate.head_sha,
        head_committed_at=candidate.head_committed_at,
        removals=candidate.queue_removals,
        failures=candidate.merge_group_failures,
        comments=candidate.comment_bodies,
        queue_history_truncated=candidate.queue_history_truncated,
        comments_truncated=candidate.comments_truncated,
        checks_truncated=candidate.checks_truncated,
        superseding_pass_at=stamp,
        owner_release_at=candidate.owner_release_at,
        labels=candidate.labels,
        required_checks_passing=candidate.checks_status.upper() == "SUCCESS",
    )


def is_priority_candidate(candidate: PRCandidate) -> bool:
    """Check whether candidate carries merge:priority label or flag."""
    return candidate.has_priority or any(str(lbl).strip().casefold() == "merge:priority" for lbl in candidate.labels)


def evaluate_pr_shepherd_eligibility(candidate: PRCandidate) -> ShepherdDecision:
    """Evaluate whether candidate PR is eligible for auto-arm, branch update, or skip."""
    repo, pr_num, priority = candidate.repo, candidate.pr_number, is_priority_candidate(candidate)

    if candidate.state.upper() != "OPEN":
        return ShepherdDecision(ShepherdAction.SKIP, pr_num, repo, reason=IneligibleReason.NOT_OPEN, priority=priority)
    # Pure decision only: live disarm execution remains deferred under #2657/#2880.
    if candidate.auto_merge_enabled or candidate.is_queued:
        _, verdict_detail = pass_at_head(candidate.review_passes, pr=pr_num, head_sha=candidate.head_sha)
        if verdict_detail == "rejected_at_head":
            return ShepherdDecision(ShepherdAction.DISARM, pr_num, repo, detail=verdict_detail, priority=priority)
        suppression = requeue_suppression(candidate)
        if suppression:
            return ShepherdDecision(ShepherdAction.DISARM, pr_num, repo, detail=suppression, priority=priority)
        if candidate.hub_hold_reason:
            return ShepherdDecision(
                ShepherdAction.DISARM,
                pr_num,
                repo,
                reason=IneligibleReason.HELD,
                detail=candidate.hub_hold_reason,
                priority=priority,
            )
    else:
        suppression = requeue_suppression(candidate)
        if suppression == "deterministic_merge_group":
            return ShepherdDecision(
                ShepherdAction.SKIP,
                pr_num,
                repo,
                reason=IneligibleReason.DETERMINISTIC_REQUEUE,
                detail=suppression,
                priority=priority,
            )
        if suppression in _UNARMED_HOLD_REASONS:
            return ShepherdDecision(
                ShepherdAction.SKIP,
                pr_num,
                repo,
                reason=_UNARMED_HOLD_REASONS[suppression],
                detail=suppression,
                priority=priority,
            )
    # Queued PRs that fail any eligibility guard must be dequeued (DISARM), not silently skipped.
    _action = ShepherdAction.DISARM if candidate.is_queued else ShepherdAction.SKIP
    if candidate.is_draft:
        return ShepherdDecision(_action, pr_num, repo, reason=IneligibleReason.DRAFT, priority=priority)
    if candidate.mergeable.upper() == "CONFLICTING":
        return ShepherdDecision(_action, pr_num, repo, reason=IneligibleReason.CONFLICT, priority=priority)
    if is_pr_held(candidate.labels, candidate.title):
        return ShepherdDecision(_action, pr_num, repo, reason=IneligibleReason.HELD, priority=priority)
    if candidate.hub_hold_reason:
        return ShepherdDecision(
            _action,
            pr_num,
            repo,
            reason=IneligibleReason.HELD,
            detail=candidate.hub_hold_reason,
            priority=priority,
        )
    if candidate.bounces >= BOUNCE_LIMIT:
        return ShepherdDecision(_action, pr_num, repo, reason=IneligibleReason.BOUNCE_LIMIT, priority=priority)
    if candidate.retry_suppressed:
        return ShepherdDecision(
            _action,
            pr_num,
            repo,
            reason=IneligibleReason.RETRY_SUPPRESSED,
            detail=candidate.retry_suppressed_detail,
            priority=priority,
        )
    if candidate.is_drained and not candidate.is_exempt:
        return ShepherdDecision(_action, pr_num, repo, reason=IneligibleReason.DRAINED, priority=priority)
    if candidate.is_queued:
        return ShepherdDecision(
            ShepherdAction.SKIP, pr_num, repo, reason=IneligibleReason.ALREADY_QUEUED, priority=priority
        )

    checks = candidate.checks_status.upper()
    if checks == "PENDING":
        return ShepherdDecision(
            ShepherdAction.SKIP, pr_num, repo, reason=IneligibleReason.CHECKS_PENDING, priority=priority
        )
    if checks != "SUCCESS":
        if _fix_pass_capped(candidate.failed_fix_passes):
            return _fix_pass_cap_decision(candidate, priority=priority)
        return ShepherdDecision(
            ShepherdAction.SKIP, pr_num, repo, reason=IneligibleReason.CHECKS_FAILED, priority=priority
        )
    if candidate.auto_merge_enabled:
        return ShepherdDecision(
            ShepherdAction.SKIP, pr_num, repo, reason=IneligibleReason.ALREADY_ARMED, priority=priority
        )

    head_sha = head_sha_or_empty(candidate.head_sha)
    if not head_sha:
        return ShepherdDecision(
            ShepherdAction.SKIP,
            pr_num,
            repo,
            reason=IneligibleReason.NO_EXACT_HEAD_PASS,
            detail="missing_pass_at_head",
            priority=priority,
        )

    line_cap = candidate.line_cap or DEFAULT_LOW_RISK_LINE_CAP
    eligibility, pass_detail = shepherd_arm_eligibility(
        review_decision=candidate.review_decision or None,
        file_paths=candidate.file_paths,
        additions=candidate.additions,
        deletions=candidate.deletions,
        line_cap=line_cap,
        labels=candidate.labels,
        checks_state=candidate.checks_status,
        files_complete=candidate.files_complete,
        pr_number=pr_num,
        head_sha=head_sha,
        review_passes=candidate.review_passes,
        review_pass_ttl_hours=candidate.review_pass_ttl_hours,
        now=candidate.now,
        author_provider=candidate.author_provider,
        author_model=candidate.author_model,
        author_login=candidate.author_login,
        family_quorum=candidate.family_quorum,
    )
    if eligibility != "reviewed":
        if _fix_pass_capped(candidate.failed_fix_passes):
            return _fix_pass_cap_decision(candidate, priority=priority)
        return ShepherdDecision(
            ShepherdAction.SKIP,
            pr_num,
            repo,
            reason=IneligibleReason.NO_EXACT_HEAD_PASS,
            detail=pass_detail,
            priority=priority,
        )
    exact_head_detail = pass_detail

    flag = get_auto_merge_flag(repo)
    arm_detail = exact_head_detail or f"Arm with {flag}"
    return ShepherdDecision(
        ShepherdAction.AUTO_ARM, pr_num, repo, merge_flag=flag, detail=arm_detail, priority=priority
    )


def rank_candidates_for_shepherding(candidates: Sequence[PRCandidate]) -> list[ShepherdDecision]:
    """Evaluate candidates and rank decisions, prioritizing merge:priority items."""
    # DISARM is a safety action (#4708): it outranks every arm and skip decision.
    action_order = {
        ShepherdAction.DISARM: 0,
        ShepherdAction.AUTO_ARM: 1,
        ShepherdAction.UPDATE_BRANCH: 2,
        ShepherdAction.SKIP: 3,
    }
    decisions = [evaluate_pr_shepherd_eligibility(c) for c in candidates]
    return sorted(decisions, key=lambda d: (action_order.get(d.action, 9), 0 if d.priority else 1, d.pr_number))
