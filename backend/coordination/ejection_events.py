"""Raw GitHub deliveries -> validated ``FailureEvent`` with a typed ``Classification`` (#4920).

Pure adapter: no network and no state. :class:`EjectionResponder` owns gating,
idempotency, issue dedupe and dispatch; this module only normalises one
delivery into the responder's input contract, so the webhook layer and the
reconcile sweep share one definition of a failure event.

Accepted deliveries (anything else returns ``None``):

- ``merge_group`` with action ``destroyed`` or ``failed_checks`` (queue ejection)
- ``workflow_run`` / ``completed`` with a failure conclusion on ``main`` (red main)
- ``check_suite`` / ``completed`` with a failure conclusion on ``main``

The event id is derived from the delivery identity (repo, event, head, run or
suite id, conclusion), never from volatile envelope fields such as ``sender``,
so a redelivery of the same event is idempotent.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from coordination.ejection_responder import (
    FAILURE_CONCLUSIONS,
    Classification,
    ContractError,
    FailureEvent,
    FailureEvidence,
    classify,
)
from head_sha import head_sha_or_empty

FAILURE_CATEGORIES: tuple[str, ...] = ("timeout", "flake", "real_test", "identity_check")
_QUEUE_ACTIONS = frozenset({"destroyed", "failed_checks"})


@dataclass(frozen=True)
class IngestedFailure:
    """One delivery that needs a responder decision, already classified."""

    event: FailureEvent
    classification: Classification


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _head_sha(value: Any) -> str:
    """Shared-validator head check: canonical lowercase SHA, or ``""`` when unusable."""
    return head_sha_or_empty(value)


def _repo_name(payload: Mapping[str, Any]) -> str:
    """The short repository name the canary allowlist and ``is_untouched_repo`` compare."""
    repo = _as_map(payload.get("repository"))
    name = _text(repo.get("name"))
    if name:
        return name
    return _text(repo.get("full_name")).rpartition("/")[2]


def _identity(event_name: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Stable delivery identity: no ``sender``, no envelope timestamps."""
    base: dict[str, Any] = {
        "event": event_name,
        "repo": _repo_name(payload),
        "action": _text(payload.get("action")),
    }
    if event_name == "merge_group":
        group = _as_map(payload.get("merge_group"))
        return {
            **base,
            "head": _text(group.get("head_sha")),
            "ref": _text(group.get("head_ref")) or _text(group.get("base_ref")),
        }
    if event_name == "workflow_run":
        run = _as_map(payload.get("workflow_run"))
        return {
            **base,
            "run": run.get("id"),
            "name": _text(run.get("name")),
            "head": _text(run.get("head_sha")),
            "conclusion": _text(run.get("conclusion")).lower(),
            "attempt": run.get("run_attempt"),
        }
    suite = _as_map(payload.get("check_suite"))
    return {
        **base,
        "suite": suite.get("id"),
        "app": _text(_as_map(suite.get("app")).get("slug")),
        "head": _text(suite.get("head_sha")),
        "conclusion": _text(suite.get("conclusion")).lower(),
    }


def _event_id(event_name: str, payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(_identity(event_name, payload), sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"github:{event_name}:{digest}"


def _classify(event: FailureEvent) -> IngestedFailure:
    classification = classify(event)
    if classification.category not in FAILURE_CATEGORIES:
        raise ContractError(f"unexpected failure category {classification.category!r}")
    return IngestedFailure(event, classification)


def _merge_group(payload: Mapping[str, Any], repo: str) -> IngestedFailure | None:
    action = _text(payload.get("action"))
    if action not in _QUEUE_ACTIONS:
        return None
    group = _as_map(payload.get("merge_group"))
    head = _head_sha(group.get("head_sha"))
    if not head:
        return None
    branch = _text(group.get("head_ref")) or _text(group.get("base_ref"))
    commit = _as_map(group.get("head_commit"))
    excerpt = "\n".join(part for part in (_text(commit.get("message")), branch) if part)
    event = FailureEvent(
        event_id=_event_id("merge_group", payload),
        repo=repo,
        source="merge_group",
        action=action,
        head_oid=head,
        branch=branch,
        conclusion="failure" if action == "failed_checks" else "cancelled",
        evidence=(FailureEvidence("merge_group", action, excerpt),),
        occurred_at=_text(commit.get("timestamp")),
    )
    return _classify(event)


def _workflow_run(payload: Mapping[str, Any], repo: str) -> IngestedFailure | None:
    if _text(payload.get("action")) != "completed":
        return None
    run = _as_map(payload.get("workflow_run"))
    if _text(run.get("head_branch")) != "main":
        return None
    conclusion = _text(run.get("conclusion")).lower()
    if conclusion not in FAILURE_CONCLUSIONS:
        return None
    head = _head_sha(run.get("head_sha"))
    if not head:
        return None
    name = _text(run.get("name")) or "workflow_run"
    excerpt = " ".join(
        part
        for part in (
            _text(run.get("display_title")),
            _text(run.get("html_url")),
            f"event={_text(run.get('event'))}" if run.get("event") else "",
            f"attempt={run.get('run_attempt')}" if run.get("run_attempt") is not None else "",
        )
        if part
    )
    event = FailureEvent(
        event_id=_event_id("workflow_run", payload),
        repo=repo,
        source="workflow_run",
        action="completed",
        head_oid=head,
        branch="main",
        conclusion=conclusion,
        evidence=(FailureEvidence(name, conclusion, excerpt),),
        occurred_at=_text(run.get("updated_at")) or _text(run.get("created_at")),
    )
    return _classify(event)


def _check_suite(payload: Mapping[str, Any], repo: str) -> IngestedFailure | None:
    if _text(payload.get("action")) != "completed":
        return None
    suite = _as_map(payload.get("check_suite"))
    if _text(suite.get("head_branch")) != "main":
        return None
    conclusion = _text(suite.get("conclusion")).lower()
    if conclusion not in FAILURE_CONCLUSIONS:
        return None
    head = _head_sha(suite.get("head_sha"))
    if not head:
        return None
    app = _as_map(suite.get("app"))
    name = _text(app.get("name")) or "check_suite"
    excerpt = " ".join(
        part
        for part in (
            _text(suite.get("details_url")) or _text(suite.get("url")),
            f"app={_text(app.get('slug'))}" if app.get("slug") else "",
            f"checks={suite.get('latest_check_runs_count')}"
            if suite.get("latest_check_runs_count") is not None
            else "",
        )
        if part
    )
    event = FailureEvent(
        event_id=_event_id("check_suite", payload),
        repo=repo,
        source="check_suite",
        action="completed",
        head_oid=head,
        branch="main",
        conclusion=conclusion,
        evidence=(FailureEvidence(name, conclusion, excerpt),),
        occurred_at=_text(suite.get("updated_at")) or _text(suite.get("created_at")),
    )
    return _classify(event)


def parse_failure_delivery(event_name: str, payload: Mapping[str, Any]) -> IngestedFailure | None:
    """Normalise one GitHub delivery.

    Pre: ``event_name`` is non-empty and ``payload`` is a decoded JSON object.
    Post: ``None`` when the delivery needs no response. Otherwise the event has
    a deterministic id, a hex head, a non-empty repo and at least one evidence
    row, and ``classification.category`` is one of :data:`FAILURE_CATEGORIES`.
    """
    if not isinstance(event_name, str) or not event_name.strip():
        raise ContractError("event_name required")
    if not isinstance(payload, Mapping):
        raise ContractError("payload must be a decoded JSON object")
    repo = _repo_name(payload)
    if not repo:
        return None
    name = event_name.strip().lower()
    if name == "merge_group":
        return _merge_group(payload, repo)
    if name == "workflow_run":
        return _workflow_run(payload, repo)
    if name == "check_suite":
        return _check_suite(payload, repo)
    return None
