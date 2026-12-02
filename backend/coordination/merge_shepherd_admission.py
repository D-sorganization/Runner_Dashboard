"""Per-head merge shepherd admission logs and the */20 two-sweep (~40m) stall alert.

Panel th_72c8d05beb3c. Incomplete or unknown evidence stays fail-closed.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from coordination.merge_shepherd import PRCandidate, ShepherdAction, ShepherdDecision

log = logging.getLogger("merge_shepherd.admission")

ELIGIBILITY_EVENT = "eligibility_decision"
ENQUEUE_EVENT = "enqueue_acknowledgement"
MERGE_GROUP_EVENT = "merge_group_start"
STALL_EVENT = "admission_stall"
CRON_MINUTES = 20
WINDOW_MINUTES = 40
_SLACK = timedelta(minutes=5)
_MAX_GAP = timedelta(minutes=WINDOW_MINUTES) + _SLACK
_ALERT_AFTER = timedelta(minutes=WINDOW_MINUTES) - _SLACK
_MERGE_GROUP_STARTED = frozenset({"AWAITING_CHECKS", "MERGEABLE", "UNMERGEABLE"})
_INCOMPLETE = frozenset(
    {
        "incomplete_queue_history",
        "incomplete_comment_history",
        "incomplete_check_page",
        "files_incomplete",
    }
)


def _head(event: str, repo: str, pr: int, head_sha: str, **fields: object) -> dict[str, Any]:
    return {"event": event, "repo": repo, "pr": pr, "head_sha": head_sha, **fields}


def evidence_posture(candidate: PRCandidate, decision: ShepherdDecision) -> str:
    """Incomplete reasons stay incomplete. Uncomputed mergeability is unknown."""
    reason = decision.reason.value if decision.reason else ""
    detail = decision.detail or ""
    if reason in _INCOMPLETE or detail in _INCOMPLETE:
        return "incomplete"
    if str(candidate.mergeable or "").upper() in {"", "UNKNOWN"}:
        return "unknown"
    return "complete"


def eligibility_event(candidate: PRCandidate, decision: ShepherdDecision, posture: str) -> dict[str, Any]:
    return _head(
        ELIGIBILITY_EVENT,
        candidate.repo,
        candidate.pr_number,
        candidate.head_sha,
        action=decision.action.value,
        reason=decision.reason.value if decision.reason else "",
        detail=decision.detail,
        evidence=posture,
        eligible=decision.action == ShepherdAction.AUTO_ARM and posture == "complete",
    )


def skipped_eligibility(*, repo: str, pr: int, head_sha: str, reason: str) -> dict[str, Any]:
    return _head(
        ELIGIBILITY_EVENT,
        repo,
        pr,
        head_sha,
        action="skip",
        reason=reason,
        detail="",
        evidence="complete",
        eligible=False,
    )


def merge_group_start_event(*, repo: str, pr: int, head_sha: str, entry: object) -> dict[str, Any]:
    """Missing entry or QUEUED has not started. Unrecognized state is unknown."""
    state = ""
    started = False
    evidence = "complete"
    if not isinstance(entry, Mapping) and entry is not None:
        evidence = "unknown"
    elif isinstance(entry, Mapping):
        state = str(entry.get("state") or "").strip().upper()
        if state in _MERGE_GROUP_STARTED:
            started = True
        elif state != "QUEUED":
            evidence = "unknown"
    return _head(MERGE_GROUP_EVENT, repo, pr, head_sha, started=started, evidence=evidence, state=state)


def enqueue_acknowledgement_event(
    *, repo: str, pr: int, head_sha: str, acknowledged: bool, exit_code: int
) -> dict[str, Any]:
    return _head(ENQUEUE_EVENT, repo, pr, head_sha, acknowledged=acknowledged, exit_code=exit_code)


def emit_admission_event(event: Mapping[str, Any]) -> None:
    log.info("%s", json.dumps(event, sort_keys=True, separators=(",", ":")))


def _verified(event: Mapping[str, Any]) -> bool:
    return (
        event.get("event") == ELIGIBILITY_EVENT
        and event.get("eligible") is True
        and event.get("evidence") == "complete"
    )


def verified_eligible_demand(events: Sequence[Mapping[str, Any]]) -> bool:
    return any(_verified(event) for event in events)


def admission_progress(events: Sequence[Mapping[str, Any]]) -> bool:
    for event in events:
        if event.get("event") == ENQUEUE_EVENT and event.get("acknowledged") is True:
            return True
        if (
            event.get("event") == MERGE_GROUP_EVENT
            and event.get("started") is True
            and event.get("evidence") == "complete"
        ):
            return True
    return False


def spare_queue_capacity(
    events: Sequence[Mapping[str, Any]],
    repo_rows: Sequence[Mapping[str, Any]],
    backoff: Sequence[str],
    *,
    threshold: int,
) -> bool:
    demanded = {str(event.get("repo") or "") for event in events if _verified(event)}
    rows = {str(row.get("repo") or ""): row for row in repo_rows}
    blocked = set(backoff)
    for repo in demanded:
        row = rows.get(repo)
        if row is None or repo in blocked:
            continue
        if int(row.get("armed_count") or 0) + int(row.get("queue_depth") or 0) <= threshold:
            return True
    return False


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def advance_admission_stall(
    previous: Mapping[str, Any] | None,
    *,
    qualifying: bool,
    observed_at: datetime,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Alert once a qualifying streak reaches two */20 intervals. A gap resets it."""
    observed = observed_at.astimezone(UTC)
    stamp = observed.isoformat()
    fresh = {"qualifying": True, "observed_at": stamp, "streak_started_at": stamp, "sweeps": 1}
    if not qualifying:
        return {"qualifying": False, "observed_at": stamp, "streak_started_at": "", "sweeps": 0}, None
    prior = previous if isinstance(previous, Mapping) else None
    prior_at = _parse_utc(prior.get("observed_at")) if prior and prior.get("qualifying") else None
    started = _parse_utc(prior.get("streak_started_at")) if prior and prior_at is not None else None
    consecutive = prior_at is not None and started is not None and timedelta(0) < (observed - prior_at) <= _MAX_GAP
    if not consecutive or started is None or prior is None:
        return fresh, None
    sweeps = int(prior.get("sweeps") or 1) + 1
    state = {"qualifying": True, "observed_at": stamp, "streak_started_at": started.isoformat(), "sweeps": sweeps}
    if sweeps < 2 or (observed - started) < _ALERT_AFTER:
        return state, None
    return state, {
        "event": STALL_EVENT,
        "policy": "two_sweep_40m",
        "sweeps": sweeps,
        "elapsed_seconds": int((observed - started).total_seconds()),
        "cron_minutes": CRON_MINUTES,
        "window_minutes": WINDOW_MINUTES,
    }


def admission_state_path() -> Path | None:
    override = os.environ.get("MERGE_SHEPHERD_ADMISSION_STATE", "").strip()
    if override:
        return Path(override)
    cache = os.environ.get("RUNNER_TOOL_CACHE", "").strip()
    if cache:
        return Path(cache) / "merge-shepherd" / "admission-state.json"
    return None


def load_admission_state(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    return raw if isinstance(raw, dict) else None


def save_admission_state(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def observed_at() -> datetime:
    raw = os.environ.get("MERGE_SHEPHERD_OBSERVED_AT", "").strip()
    parsed = _parse_utc(raw) if raw else None
    return parsed if parsed is not None else datetime.now(UTC)
