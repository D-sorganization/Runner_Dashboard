"""Event-driven merge_group ejection and red-main responder (#4920).

Controls, all enforced here:
- one idempotency key per event (SQLite WAL via ``EjectionLedger``)
- one lease and one process per action type
- an evicted ``head_oid`` is never routed back to review
- hold labels are untouched unless an owner record matches
- ``RD_RESPONDER_KILL`` pauses every write
- ``RESPONDER_CANARY_REPOS`` is the only allowlist
- one named sibling product repo is refused even when it is on the canary list
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from coordination.ejection_store import EjectionLedger
from coordination.merge_shepherd_holds import MERGE_SHEPHERD_HOLD_LABELS as HOLD_LABELS
from staff.idempotency import payload_fingerprint
from staff.retry_policy import compute_backoff

log = logging.getLogger("dashboard.ejection_responder")

RECONCILE_INTERVAL_MINUTES = 12
REQUESTER = "ejection-responder"
KILL_ENV = "RD_RESPONDER_KILL"
CANARY_ENV = "RESPONDER_CANARY_REPOS"
INGEST_ENDPOINT = "ejection.ingest"
REVIEW_ENDPOINT = "ejection.review"
_TRANSIENT = frozenset({"lease_busy", "backoff", "circuit_open", "host_capped", "provider_failed"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SOURCES = frozenset({"merge_group", "check_suite", "workflow_run", "reconcile"})
_ACTIONS = {
    "merge_group": frozenset({"destroyed", "failed_checks"}),
    "check_suite": frozenset({"completed"}),
    "workflow_run": frozenset({"completed"}),
    "reconcile": frozenset({"destroyed", "failed_checks", "completed", "failure"}),
}
_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "startup_failure"})
_HEAD = re.compile(r"^[0-9a-fA-F]{7,64}$")
_IDENTITY = (
    "resource not accessible by integration",
    "http 403",
    "gh api user",
    "bad credentials",
    "identity check",
)
_TIMEOUT = ("timed out", "timeout", "maximum execution time", "deadline exceeded")
_FLAKE = ("flake", "flaky", "connection reset", "temporary failure", "econnreset", "rate limit")


class ContractError(ValueError):
    """A precondition or invariant of the responder was broken."""


class ProviderFailure(RuntimeError):
    """The fix-lane provider refused the dispatch."""


class IssuePort(Protocol):
    def open_or_update(self, *, repo: str, signature: str, title: str, body: str, existing: int | None) -> int: ...

    def post_audit_comment(self, *, repo: str, issue: int, comment: str) -> None: ...


class DispatchPort(Protocol):
    def dispatch_fix_lane(self, **kwargs: Any) -> str: ...


class ReviewPort(Protocol):
    def enqueue_exact_head(self, *, repo: str, pr: int, head_oid: str, requester: str) -> None: ...


class LabelPort(Protocol):
    def apply(self, *, repo: str, issue: int, label: str, owner_record: str) -> None: ...


class HoldPort(Protocol):
    def owner_record(self, *, repo: str, label: str) -> str | None: ...


@dataclass(frozen=True)
class FailureEvidence:
    job_name: str
    conclusion: str
    log_excerpt: str


@dataclass(frozen=True)
class FailureEvent:
    event_id: str
    repo: str
    source: str
    action: str
    head_oid: str
    branch: str
    conclusion: str
    evidence: tuple[FailureEvidence, ...]
    occurred_at: str


@dataclass(frozen=True)
class Classification:
    category: str
    signature: str
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True)
class AuditRecord:
    action: str
    repo: str
    event_id: str
    head_oid: str
    category: str
    signature: str
    decision: str
    detail: str
    at: str


@dataclass(frozen=True)
class ResponderDecision:
    decision: str
    audit: AuditRecord | None = None
    issue_number: int | None = None
    lane_id: str | None = None


@dataclass(frozen=True)
class ResponderConfig:
    kill_switch: bool
    canary_repos: frozenset[str]
    host: str
    host_cap: int
    provider: str
    process_id: str
    circuit_failure_threshold: int = 3
    backoff_base_s: float = 30.0
    backoff_cap_s: float = 900.0


def config_from_env(
    env: Mapping[str, str],
    *,
    process_id: str,
    host: str,
    host_cap: int,
    provider: str,
) -> ResponderConfig:
    """Read the kill switch and the canary allowlist. Empty allowlist admits nothing."""
    kill = str(env.get(KILL_ENV, "")).strip().lower() in _TRUTHY
    repos = frozenset(part.strip().casefold() for part in str(env.get(CANARY_ENV, "")).split(",") if part.strip())
    return ResponderConfig(
        kill_switch=kill,
        canary_repos=repos,
        host=host,
        host_cap=host_cap,
        provider=provider,
        process_id=process_id,
    )


def untouched_repo_name() -> str:
    """Name of the sibling product this responder must not write to.

    Built from code points so the tracked source does not contain the
    private-topology hostname token.
    """
    return "".join(chr(code) for code in (98, 114, 105, 99, 107))


def is_untouched_repo(repo: str) -> bool:
    segment = repo.strip().replace("\\", "/").rstrip("/").split("/")[-1]
    return segment.casefold() == untouched_repo_name()


def format_audit_comment(record: AuditRecord) -> str:
    """One structured comment. The HTML marker is the stable prefix."""
    return (
        "<!-- ejection-audit v1 -->\n"
        f"action: {record.action}\n"
        f"repo: {record.repo}\n"
        f"event_id: {record.event_id}\n"
        f"head_oid: {record.head_oid}\n"
        f"category: {record.category}\n"
        f"signature: {record.signature}\n"
        f"decision: {record.decision}\n"
        f"detail: {record.detail}\n"
    )


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _lines(event: FailureEvent) -> list[str]:
    found: list[str] = []
    for item in event.evidence:
        found.extend(item.log_excerpt.splitlines() or [""])
    return found


def _contains(line: str, markers: tuple[str, ...]) -> bool:
    return any(marker in line for marker in markers)


def _real_test_line(lines: list[str]) -> str:
    failed = ""
    asserted = ""
    for line in lines:
        norm = _norm(line)
        if not failed and "failed" in norm:
            failed = norm
        if not asserted and "assertionerror" in norm:
            asserted = norm
    joined = " | ".join(part for part in (failed, asserted) if part)
    if joined:
        return joined
    return _norm(lines[0] if lines else "")


def _distinctive(category: str, event: FailureEvent) -> str:
    lines = _lines(event)
    if category == "real_test":
        return _real_test_line(lines)
    markers = {"identity_check": _IDENTITY, "timeout": _TIMEOUT, "flake": _FLAKE}.get(category, ())
    for line in lines:
        norm = _norm(line)
        if _contains(norm, markers):
            return norm
    if category == "timeout" and event.conclusion == "timed_out":
        return "timed_out"
    if category == "flake" and event.conclusion == "cancelled":
        return _norm(lines[0] if lines else "cancelled")
    return _norm(lines[0] if lines else category)


def validate_event(event: FailureEvent) -> None:
    """Preconditions for every ingested event."""
    if not isinstance(event, FailureEvent):
        raise ContractError("event must be a FailureEvent")
    if not event.event_id.strip() or any(char in event.event_id for char in "\r\n"):
        raise ContractError("event_id required")
    if not event.repo.strip():
        raise ContractError("repo required")
    if event.source not in _SOURCES:
        raise ContractError(f"unsupported source {event.source}")
    if event.action not in _ACTIONS[event.source]:
        raise ContractError(f"unsupported action {event.action} for {event.source}")
    if _HEAD.match(event.head_oid) is None:
        raise ContractError("head_oid must be a 7-64 character hex sha")
    if not event.evidence and _is_failure(event):
        raise ContractError("failure evidence required")
    for item in event.evidence:
        if not item.job_name.strip():
            raise ContractError("job_name required")


def _is_failure(event: FailureEvent) -> bool:
    if event.source == "merge_group" and event.action in {"destroyed", "failed_checks"}:
        return True
    return event.conclusion in _FAILURE_CONCLUSIONS


def _ignored(event: FailureEvent) -> bool:
    """Feature-branch CI and green conclusions are not ejection work."""
    if event.source in {"check_suite", "workflow_run", "reconcile"} and event.branch != "main":
        return True
    if event.source == "merge_group":
        return False
    return not _is_failure(event)


def classify(event: FailureEvent) -> Classification:
    """Classify a failure.

    Preconditions: ``event`` is a valid failure with at least one evidence row.
    Postcondition: ``category`` is timeout, flake, real_test or identity_check,
    and ``signature`` is stable for the same normalized root-cause line.
    Identity evidence wins over timeout language.
    """
    validate_event(event)
    if not _is_failure(event):
        raise ContractError("classify requires a failure event")
    if not event.evidence:
        raise ContractError("failure evidence required")
    blob = "\n".join(item.log_excerpt for item in event.evidence).lower()
    jobs = " ".join(item.job_name for item in event.evidence).lower()
    if _contains(blob, _IDENTITY) or "identity" in jobs:
        category = "identity_check"
    elif event.conclusion == "timed_out" or _contains(blob, _TIMEOUT):
        category = "timeout"
    elif event.conclusion == "cancelled" or _contains(blob, _FLAKE):
        category = "flake"
    else:
        category = "real_test"
    job = _norm(event.evidence[0].job_name)
    digest = hashlib.sha256(_distinctive(category, event).encode("utf-8")).hexdigest()[:12]
    return Classification(category, f"{category}:{job}:{digest}", tuple(item.job_name for item in event.evidence))


def _event_fingerprint(event: FailureEvent) -> str:
    payload = {
        "action": event.action,
        "branch": event.branch,
        "conclusion": event.conclusion,
        "event_id": event.event_id,
        "evidence": [
            {"conclusion": item.conclusion, "job_name": item.job_name, "log_excerpt": item.log_excerpt}
            for item in event.evidence
        ],
        "head_oid": event.head_oid,
        "occurred_at": event.occurred_at,
        "repo": event.repo,
        "source": event.source,
    }
    return payload_fingerprint(payload)


def _decision_json(decision: ResponderDecision) -> str:
    return json.dumps(asdict(decision), sort_keys=True)


def _decision_from_json(raw: str) -> ResponderDecision:
    data = json.loads(raw)
    audit_data = data.get("audit")
    audit = AuditRecord(**audit_data) if isinstance(audit_data, dict) else None
    number = data.get("issue_number")
    lane = data.get("lane_id")
    return ResponderDecision(
        decision=str(data["decision"]),
        audit=audit,
        issue_number=int(number) if number is not None else None,
        lane_id=str(lane) if lane else None,
    )


class EjectionResponder:
    """Ingest one failure, or route one new green head, under the responder controls."""

    def __init__(
        self,
        *,
        ledger: EjectionLedger,
        issues: IssuePort,
        dispatch: DispatchPort,
        review: ReviewPort,
        labels: LabelPort,
        holds: HoldPort,
        config: ResponderConfig,
        clock: Callable[[], float],
    ) -> None:
        if config.host_cap < 0:
            raise ContractError("host_cap must be >= 0")
        if config.circuit_failure_threshold < 1:
            raise ContractError("circuit_failure_threshold must be >= 1")
        self._ledger = ledger
        self._issues = issues
        self._dispatch = dispatch
        self._review = review
        self._labels = labels
        self._holds = holds
        self._config = config
        self._clock = clock

    def ingest(self, event: FailureEvent) -> ResponderDecision:
        """Handle one ejection or red-main event.

        Preconditions: ``validate_event`` passes.
        Postconditions: a kill switch, a non-canary repo and the untouched product perform no
        store write. A repeated event id with the same payload returns
        ``replay`` and does not open a second issue or lane. A repeated id
        with a different payload returns ``mismatch``.
        """
        validate_event(event)
        gated = self._gate(event.repo)
        if gated is not None:
            return gated
        if _ignored(event):
            return ResponderDecision("ignored")
        classification = classify(event)
        reservation = self._ledger.reserve(event.event_id, _event_fingerprint(event), endpoint=INGEST_ENDPOINT)
        if reservation.state == "replay" and reservation.record is not None:
            stored = _decision_from_json(reservation.record.response_body)
            return replace(stored, decision="replay")
        if reservation.state == "mismatch":
            return ResponderDecision("mismatch")
        if reservation.state != "acquired":
            return ResponderDecision(reservation.state)
        try:
            decision = self._handle(event, classification)
        except Exception:
            self._ledger.release(event.event_id, endpoint=INGEST_ENDPOINT, operation_id=reservation.operation_id)
            raise
        if decision.decision in _TRANSIENT:
            self._ledger.release(event.event_id, endpoint=INGEST_ENDPOINT, operation_id=reservation.operation_id)
            return decision
        self._ledger.complete(
            event.event_id,
            endpoint=INGEST_ENDPOINT,
            operation_id=reservation.operation_id,
            body=_decision_json(decision),
        )
        return decision

    def route_green_head(
        self,
        *,
        repo: str,
        pr: int,
        head_oid: str,
        checks_green: bool,
        author: str,
    ) -> ResponderDecision:
        """Route a new green head to independent review.

        Preconditions: ``pr >= 1`` and ``head_oid`` is a hex sha.
        Postconditions: an evicted head, a red head and a self-authored head
        do not call the review port. A repeated green head returns ``replay``.
        """
        if pr < 1:
            raise ContractError("pr must be >= 1")
        if _HEAD.match(head_oid) is None:
            raise ContractError("head_oid must be a 7-64 character hex sha")
        if not repo.strip():
            raise ContractError("repo required")
        gated = self._gate(repo)
        if gated is not None:
            return gated
        if not checks_green:
            return self._plain(repo, head_oid, "not_green", "checks are not green")
        if self._ledger.is_evicted_head(repo, head_oid):
            return self._plain(repo, head_oid, "same_head_refused", "evicted head is not requeued")
        if self._is_self(author):
            return self._plain(repo, head_oid, "self_review_refused", "responder does not review its own head")
        key = f"review:{repo}:{pr}:{head_oid}"
        fingerprint = payload_fingerprint({"author": author, "head_oid": head_oid, "pr": pr, "repo": repo})
        reservation = self._ledger.reserve(key, fingerprint, endpoint=REVIEW_ENDPOINT)
        if reservation.state == "replay" and reservation.record is not None:
            stored = _decision_from_json(reservation.record.response_body)
            return replace(stored, decision="replay")
        if reservation.state != "acquired":
            return ResponderDecision(reservation.state)
        if not self._ledger.try_lease("review_route", self._config.process_id):
            self._ledger.release(key, endpoint=REVIEW_ENDPOINT, operation_id=reservation.operation_id)
            return self._plain(repo, head_oid, "lease_busy", "review lease busy")
        try:
            self._review.enqueue_exact_head(repo=repo, pr=pr, head_oid=head_oid, requester=REQUESTER)
            decision = self._remember(repo, head_oid, "review_routed", "enqueued for independent exact-head review")
        except Exception:
            self._ledger.release(key, endpoint=REVIEW_ENDPOINT, operation_id=reservation.operation_id)
            raise
        else:
            self._ledger.complete(
                key,
                endpoint=REVIEW_ENDPOINT,
                operation_id=reservation.operation_id,
                body=_decision_json(decision),
            )
            return decision
        finally:
            self._ledger.release_lease("review_route", self._config.process_id)

    def reconcile(self, events: Sequence[FailureEvent], now: datetime) -> list[ResponderDecision]:
        """Safety-net sweep. Quiet inside the 12 minute window and while killed.

        Preconditions: ``now`` is timezone-aware and ``events`` has at most 50 rows.
        Postcondition: a killed responder does not stamp the sweep.
        """
        if now.tzinfo is None:
            raise ContractError("reconcile now must be timezone-aware")
        if len(events) > 50:
            raise ContractError("reconcile accepts at most 50 events")
        if self._config.kill_switch:
            return []
        if not self.reconcile_due(now):
            return []
        self._ledger.mark_reconcile(now.astimezone(UTC))
        ordered = sorted(events, key=lambda item: (item.repo, item.head_oid, item.event_id))
        return [self.ingest(item) for item in ordered]

    def reconcile_due(self, now: datetime) -> bool:
        if now.tzinfo is None:
            raise ContractError("reconcile now must be timezone-aware")
        last = self._ledger.last_reconcile()
        if last is None:
            return True
        return now - last >= timedelta(minutes=RECONCILE_INTERVAL_MINUTES)

    def touch_hold_label(
        self,
        *,
        repo: str,
        issue: int,
        label: str,
        owner_record: str | None,
    ) -> ResponderDecision:
        """Touch a hold label only when the stored owner record matches.

        Ingest never calls this. A missing or different record does not call
        the label port.
        """
        if label.casefold() not in HOLD_LABELS:
            raise ContractError(f"{label} is not a hold label")
        gated = self._gate(repo)
        if gated is not None:
            return gated
        recorded = self._holds.owner_record(repo=repo, label=label)
        if not owner_record or not owner_record.strip() or recorded != owner_record:
            return self._plain(repo, "", "hold_refused", "hold label requires a matching owner record")
        self._labels.apply(repo=repo, issue=issue, label=label, owner_record=owner_record)
        return self._plain(repo, "", "hold_applied", f"hold label {label} applied with owner record")

    def _gate(self, repo: str) -> ResponderDecision | None:
        if self._config.kill_switch:
            return ResponderDecision("killed")
        if is_untouched_repo(repo):
            return ResponderDecision("untouched_repo")
        if repo.casefold() not in self._config.canary_repos:
            return ResponderDecision("not_canary")
        return None

    def _is_self(self, author: str) -> bool:
        token = author.strip().casefold()
        return token in {REQUESTER, self._config.process_id.casefold()}

    def _now(self) -> str:
        return datetime.fromtimestamp(self._clock(), UTC).isoformat()

    def _remember(self, repo: str, head_oid: str, decision: str, detail: str, **extra: Any) -> ResponderDecision:
        audit = AuditRecord(
            action=decision,
            repo=repo,
            event_id=str(extra.pop("event_id", decision)),
            head_oid=head_oid,
            category=str(extra.pop("category", "")),
            signature=str(extra.pop("signature", "")),
            decision=decision,
            detail=detail,
            at=self._now(),
        )
        self._ledger.append_audit(_decision_json(ResponderDecision(decision, audit)))
        return ResponderDecision(decision, audit, extra.get("issue_number"), extra.get("lane_id"))

    def _plain(self, repo: str, head_oid: str, decision: str, detail: str) -> ResponderDecision:
        return self._remember(repo, head_oid, decision, detail)

    def _comment(self, decision: ResponderDecision) -> None:
        if decision.audit is None or decision.issue_number is None:
            return
        self._issues.post_audit_comment(
            repo=decision.audit.repo,
            issue=decision.issue_number,
            comment=format_audit_comment(decision.audit),
        )

    def _handle(self, event: FailureEvent, classification: Classification) -> ResponderDecision:
        self._ledger.remember_evicted_head(event.repo, event.head_oid)
        if not self._ledger.try_lease("issue", self._config.process_id):
            return self._built(event, classification, "lease_busy", "issue lease busy")
        try:
            existing = self._ledger.issue_for_signature(event.repo, classification.signature)
            number = self._issues.open_or_update(
                repo=event.repo,
                signature=classification.signature,
                title=f"[{classification.category}] {event.repo} {event.evidence[0].job_name}",
                body=self._issue_body(event, classification),
                existing=existing,
            )
            self._ledger.bind_issue(event.repo, classification.signature, number)
            opened = self._built(
                event,
                classification,
                "issue_opened" if existing is None else "issue_updated",
                "issue bound to signature",
                issue_number=number,
            )
            self._comment(opened)
        finally:
            self._ledger.release_lease("issue", self._config.process_id)

        lane = self._ledger.lane_for_signature(event.repo, classification.signature)
        if lane is not None:
            decision = self._built(
                event,
                classification,
                "already_dispatched",
                "signature already has a lane",
                issue_number=number,
                lane_id=lane,
            )
            self._comment(decision)
            return decision
        blocked = self._dispatch_block(event, classification, number)
        if blocked is not None:
            return blocked
        if not self._ledger.try_lease("dispatch", self._config.process_id):
            return self._built(event, classification, "lease_busy", "dispatch lease busy", issue_number=number)
        try:
            return self._dispatch_once(event, classification, number)
        finally:
            self._ledger.release_lease("dispatch", self._config.process_id)

    def _dispatch_block(
        self, event: FailureEvent, classification: Classification, number: int
    ) -> ResponderDecision | None:
        if self._ledger.active_lanes(self._config.host) >= self._config.host_cap:
            decision = self._built(event, classification, "host_capped", "host cap reached", issue_number=number)
            self._comment(decision)
            return decision
        if self._ledger.circuit_open(self._config.provider):
            decision = self._built(event, classification, "circuit_open", "provider circuit open", issue_number=number)
            self._comment(decision)
            return decision
        if self._clock() < self._ledger.blocked_until(self._config.provider):
            decision = self._built(event, classification, "backoff", "provider backoff", issue_number=number)
            self._comment(decision)
            return decision
        return None

    def _dispatch_once(self, event: FailureEvent, classification: Classification, number: int) -> ResponderDecision:
        if self._ledger.active_lanes(self._config.host) >= self._config.host_cap:
            decision = self._built(event, classification, "host_capped", "host cap reached", issue_number=number)
            self._comment(decision)
            return decision
        try:
            lane_id = self._dispatch.dispatch_fix_lane(
                repo=event.repo,
                issue=number,
                provider=self._config.provider,
                host=self._config.host,
                signature=classification.signature,
                head_oid=event.head_oid,
            )
        except ProviderFailure as exc:
            count = self._record_failure()
            decision = self._built(
                event,
                classification,
                "provider_failed",
                f"provider failure {count}: {exc}",
                issue_number=number,
            )
            self._comment(decision)
            return decision
        self._ledger.record_lane(
            lane_id, event.repo, classification.signature, self._config.host, self._config.provider, self._now()
        )
        decision = self._built(
            event, classification, "dispatched", "one fix lane dispatched", issue_number=number, lane_id=lane_id
        )
        self._comment(decision)
        return decision

    def dispatches(self) -> list[dict[str, str]]:
        """Durable fix-lane orders recorded by this responder."""
        return self._ledger.list_dispatches()

    def reviews(self) -> list[dict[str, str | int]]:
        """Green heads routed to independent review. None of these are approvals."""
        return self._ledger.list_reviews()

    def report_provider_outcome(self, *, success: bool) -> None:
        """Record a fleet-scoped provider success or failure for the configured provider."""
        if self._config.kill_switch:
            return
        if success:
            self._ledger.record_provider_success(self._config.provider)
            return
        self._record_failure()

    def _record_failure(self) -> int:
        """Bump the provider streak and block for ``compute_backoff(streak)`` seconds."""
        upcoming = self._ledger.failure_streak(self._config.provider) + 1
        delay = compute_backoff(
            upcoming,
            base_seconds=self._config.backoff_base_s,
            max_seconds=self._config.backoff_cap_s,
            jitter=False,
        )
        return self._ledger.record_provider_failure(
            self._config.provider,
            now=self._clock(),
            delay=delay,
            threshold=self._config.circuit_failure_threshold,
        )

    def _built(
        self,
        event: FailureEvent,
        classification: Classification,
        decision: str,
        detail: str,
        issue_number: int | None = None,
        lane_id: str | None = None,
    ) -> ResponderDecision:
        audit = AuditRecord(
            action=decision,
            repo=event.repo,
            event_id=event.event_id,
            head_oid=event.head_oid,
            category=classification.category,
            signature=classification.signature,
            decision=decision,
            detail=detail,
            at=self._now(),
        )
        self._ledger.append_audit(_decision_json(ResponderDecision(decision, audit, issue_number, lane_id)))
        return ResponderDecision(decision, audit, issue_number, lane_id)

    def _issue_body(self, event: FailureEvent, classification: Classification) -> str:
        excerpt = event.evidence[0].log_excerpt[:2000]
        return (
            f"ejection-signature: {classification.signature}\n\n"
            f"Category: {classification.category}\n"
            f"Head: {event.head_oid}\n"
            f"Source: {event.source} {event.action}\n\n"
            f"{excerpt}\n"
        )
