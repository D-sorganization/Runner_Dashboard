"""Per-head merge shepherd admission logs and the */20 two-sweep (~40m) stall alert.

Panel th_72c8d05beb3c. Observability only: incomplete or unknown evidence is
recorded conservatively on the eligibility event and arming behaviour matches main.
Streak state is per-runner, so the alert assumes consecutive sweeps share a runner.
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
Events = Sequence[Mapping[str, Any]]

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
_INCOMPLETE = ("incomplete_queue_history", "incomplete_comment_history", "incomplete_check_page", "files_incomplete")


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


def withdraw_eligibility(events: Sequence[dict[str, Any]], *, repo: str, pr: int, reason: str) -> None:
    """Post: every eligibility row for ``repo#pr`` reads ineligible for ``reason``."""
    for event in events:
        if (event.get("event"), event.get("repo"), event.get("pr")) == (ELIGIBILITY_EVENT, repo, pr):
            event.update(action="skip", reason=reason, eligible=False)


def merge_group_start_event(*, repo: str, pr: int, head_sha: str, entry: object) -> dict[str, Any]:
    """Missing entry or QUEUED has not started. Unrecognized state is unknown."""
    if entry is None:
        return _head(MERGE_GROUP_EVENT, repo, pr, head_sha, started=False, evidence="complete", state="")
    if not isinstance(entry, Mapping):
        return _head(MERGE_GROUP_EVENT, repo, pr, head_sha, started=False, evidence="unknown", state="")
    state = str(entry.get("state") or "").strip().upper()
    started = state in _MERGE_GROUP_STARTED
    evidence = "complete" if started or state == "QUEUED" else "unknown"
    return _head(MERGE_GROUP_EVENT, repo, pr, head_sha, started=started, evidence=evidence, state=state)


def enqueue_acknowledgement_event(
    *, repo: str, pr: int, head_sha: str, acknowledged: bool, exit_code: int
) -> dict[str, Any]:
    return _head(ENQUEUE_EVENT, repo, pr, head_sha, acknowledged=acknowledged, exit_code=exit_code)


def emit_admission_event(event: Mapping[str, Any]) -> None:
    log.info("%s", json.dumps(event, sort_keys=True, separators=(",", ":")))


def _verified(event: Mapping[str, Any]) -> bool:
    return (event.get("event"), event.get("eligible"), event.get("evidence")) == (ELIGIBILITY_EVENT, True, "complete")


def verified_eligible_demand(events: Events) -> bool:
    return any(_verified(event) for event in events)


def admission_progress(events: Events) -> bool:
    return any(
        (event.get("event"), event.get("acknowledged")) == (ENQUEUE_EVENT, True)
        or (event.get("event"), event.get("started"), event.get("evidence")) == (MERGE_GROUP_EVENT, True, "complete")
        for event in events
    )


def spare_queue_capacity(events: Events, repo_rows: Events, backoff: Sequence[str], *, threshold: int) -> bool:
    demanded = {str(event.get("repo") or "") for event in events if _verified(event)}
    rows = {str(row.get("repo") or ""): row for row in repo_rows}
    blocked = set(backoff)
    for repo in demanded:
        row = rows.get(repo)
        if row is None or repo in blocked or row.get("armed_count") is None or row.get("queue_depth") is None:
            continue
        if int(row["armed_count"]) + int(row["queue_depth"]) <= threshold:
            return True
    return False


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def advance_admission_stall(
    previous: Mapping[str, Any] | None,
    *,
    qualifying: bool,
    observed_at: datetime,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Alert on every qualifying sweep once the streak passes two */20 intervals; a gap resets it."""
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
    """Per-runner tool-cache path; a sweep on another runner restarts the streak."""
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
    return _parse_utc(raw) or datetime.now(UTC)
