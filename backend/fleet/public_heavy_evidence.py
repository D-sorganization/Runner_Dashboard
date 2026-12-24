"""Recorded-evidence loader for the public-heavy readiness audit (#3995).

Turns operator-recorded JSON files (runner-group policy, repo visibility and two
unedited ``GET /api/queue/diagnose`` responses) into the typed inputs of
``audit_public_heavy_readiness``. Verdict-shaped fields are refused, so the
report is always recomputed from raw fields. All contracts are explicit raises.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from .public_heavy_visibility_audit import (
    DiagnoseSnapshot,
    PoolReadinessAuditReport,
    PublicHeavyAuditError,
    RunnerGroupPolicySnapshot,
    audit_public_heavy_readiness,
    load_public_heavy_manifest,
)

GROUP_FIELDS: Final[frozenset[str]] = frozenset(
    {"name", "visibility", "allows_public_repositories", "environment", "selected_repositories"}
)
# Top-level keys of the ``diagnose_queue()`` response; tests pin this set to the live endpoint.
DIAGNOSE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "runner_pool",
        "queued_runs_found",
        "queued_jobs_count",
        "jobs_sampled",
        "waiting_for_fleet",
        "waiting_for_generic_self_hosted",
        "waiting_for_self_hosted",
        "waiting_for_github_hosted",
        "runner_groups",
        "runner_groups_restricted",
        "pick_runner_misconfig",
        "label_breakdown",
        "bottleneck",
        "sampled_jobs",
        "errors",
        "wait_reason_classification",
        "workflow_label_policy",
        "queue_snapshot",
        "generated_at",
    }
)
DIAGNOSE_ERROR_FIELDS: Final[tuple[str, ...]] = ("runner_inventory", "job_details", "provisioning")
# "cache" is at most 60 s old; "stale", "partial" and "unavailable" are never evidence.
COMPLETE_QUEUE_SOURCES: Final[tuple[str, ...]] = ("live", "cache")


def _reject_constant(constant: str) -> float:
    raise PublicHeavyAuditError("NON_FINITE_JSON", f"input JSON contains non-finite constant {constant!r}")


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise PublicHeavyAuditError("MISSING_INPUT", f"{label} file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise PublicHeavyAuditError("INVALID_JSON", f"{label} file is not valid UTF-8: {path}") from exc
    try:
        payload = json.loads(text, parse_constant=_reject_constant)
    except PublicHeavyAuditError:
        raise
    except ValueError as exc:
        raise PublicHeavyAuditError("INVALID_JSON", f"{label} file is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise PublicHeavyAuditError("INVALID_JSON", f"{label} file must decode to a JSON object")
    return payload


def _require_known_fields(data: dict[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise PublicHeavyAuditError(
            "UNEXPECTED_FIELDS",
            f"{label} carries unknown field(s) {unknown}; the verdict is recomputed from raw "
            "fields, never read from the input",
        )


def _str_tuple(data: dict[str, Any], key: str, label: str) -> tuple[str, ...]:
    value = data.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PublicHeavyAuditError("INVALID_INPUT", f"{label}.{key} must be a JSON array of strings")
    return tuple(value)


def _object(data: dict[str, Any], key: str, label: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise PublicHeavyAuditError("INVALID_INPUT", f"{label}.{key} must be a JSON object")
    return value


def _objects(data: dict[str, Any], key: str, label: str) -> list[dict[str, Any]]:
    value = data.get(key)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise PublicHeavyAuditError("INVALID_INPUT", f"{label}.{key} must be a JSON array of objects")
    return value


def _build_group(data: dict[str, Any]) -> RunnerGroupPolicySnapshot:
    _require_known_fields(data, GROUP_FIELDS, "runner-group")
    payload = {**data, "selected_repositories": _str_tuple(data, "selected_repositories", "runner-group")}
    try:
        return RunnerGroupPolicySnapshot(**payload)
    except (TypeError, PublicHeavyAuditError) as exc:
        if isinstance(exc, PublicHeavyAuditError):
            raise
        raise PublicHeavyAuditError("INVALID_INPUT", f"runner-group record is malformed: {exc}") from exc


def parse_timestamp(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise PublicHeavyAuditError("INVALID_TIMESTAMP", f"{label} must be a non-empty ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise PublicHeavyAuditError("INVALID_TIMESTAMP", f"{label} is not ISO-8601: {value!r}") from exc
    if parsed.tzinfo is None:
        raise PublicHeavyAuditError("INVALID_TIMESTAMP", f"{label} must be timezone-aware: {value!r}")
    return parsed.astimezone(UTC)


def _recorded_at(data: dict[str, Any], label: str) -> tuple[datetime, datetime]:
    """When the response was built, and when the queue data inside it was."""
    queue = _object(data, "queue_snapshot", label)
    return (
        parse_timestamp(data.get("generated_at"), f"{label}.generated_at"),
        parse_timestamp(queue.get("generated_at"), f"{label}.queue_snapshot.generated_at"),
    )


def _snapshot_age_sec(data: dict[str, Any], label: str, now: datetime) -> float:
    recorded = _recorded_at(data, label)
    if max(recorded) > now:
        raise PublicHeavyAuditError(
            "INVALID_TIMESTAMP",
            f"{label}.generated_at is in the future relative to --now: {max(recorded).isoformat()!r}",
        )
    return (now - min(recorded)).total_seconds()


def _require_ordered(before: dict[str, Any], after: dict[str, Any]) -> None:
    """Refuse one snapshot used twice, or a pair recorded in the wrong order."""
    pairs = zip(_recorded_at(before, "diagnose-before"), _recorded_at(after, "diagnose-after"), strict=True)
    if any(later <= earlier for earlier, later in pairs):
        raise PublicHeavyAuditError(
            "SNAPSHOT_ORDER", "diagnose-after must be a new snapshot recorded later than diagnose-before"
        )


def _require_complete(data: dict[str, Any], label: str) -> None:
    """Refuse degraded responses: their empty lists do not prove zero mismatches."""
    errors = _object(data, "errors", label)
    for field in DIAGNOSE_ERROR_FIELDS:
        if field not in errors:
            raise PublicHeavyAuditError("INVALID_INPUT", f"{label}.errors.{field} is missing")
        if errors[field]:
            raise PublicHeavyAuditError(
                "INCOMPLETE_SNAPSHOT", f"{label}.errors.{field} is set; record a new snapshot: {errors[field]!r}"
            )
    queue = _object(data, "queue_snapshot", label)
    source = queue.get("data_source")
    if source not in COMPLETE_QUEUE_SOURCES or queue.get("complete") is not True:
        raise PublicHeavyAuditError(
            "INCOMPLETE_SNAPSHOT",
            f"{label} queue data is not complete (data_source={source!r}, complete={queue.get('complete')!r}); "
            "record a new snapshot",
        )
    if queue.get("sample_truncated") is not False:
        raise PublicHeavyAuditError(
            "INCOMPLETE_SNAPSHOT",
            f"{label} sampled only part of the queue, so its mismatch count is a lower bound; record a new snapshot",
        )


def _heavy_jobs(data: dict[str, Any], key: str, label: str, pool: str) -> list[dict[str, Any]]:
    return [job for job in _objects(data, key, label) if pool in _str_tuple(job, "labels", f"{label}.{key}[]")]


def _require_heavy_backlog(data: dict[str, Any], label: str) -> None:
    """Refuse a snapshot with no heavy job: a backlog that vanished was not shown to be served."""
    pool = data["workflow_label_policy"]["group_label"]
    if not _heavy_jobs(data, "sampled_jobs", label, pool):
        raise PublicHeavyAuditError(
            "NO_HEAVY_JOBS_OBSERVED",
            f"{label} sampled no queued job requesting {pool!r}; record a new snapshot while heavy jobs are queued",
        )


def _build_diagnose(data: dict[str, Any], label: str, now: datetime) -> DiagnoseSnapshot:
    """Derive the audit snapshot from one unedited ``GET /api/queue/diagnose`` response.

    ``serving_pools`` is the policy's group label once an online runner carries it,
    plus any runner group GitHub reports for a sampled public-heavy job. The
    endpoint has no ``matched_pool``, and its ``provisioning_verdict`` is ignored.
    """
    _require_known_fields(data, DIAGNOSE_FIELDS, label)
    _require_complete(data, label)
    policy = _object(data, "workflow_label_policy", label)
    pool = policy.get("group_label")
    online = policy.get("online_runners_with_label")
    if not isinstance(pool, str) or not pool.strip():
        raise PublicHeavyAuditError("INVALID_INPUT", f"{label}.workflow_label_policy.group_label must be a string")
    if type(online) is not int:
        raise PublicHeavyAuditError(
            "INVALID_INPUT", f"{label}.workflow_label_policy.online_runners_with_label must be an int"
        )
    serving = {pool} if online > 0 else set()
    for job in _heavy_jobs(data, "sampled_jobs", label, pool):
        group = job.get("runner_group_name")
        if group is not None and not isinstance(group, str):
            raise PublicHeavyAuditError("INVALID_INPUT", f"{label}.sampled_jobs[].runner_group_name must be a string")
        if group:
            serving.add(group)
    return DiagnoseSnapshot(
        online_runners_with_label=online,
        label_mismatch_count=len(_heavy_jobs(data, "pick_runner_misconfig", label, pool)),
        matched_pool=None,
        serving_pools=tuple(sorted(serving)),
        snapshot_age_sec=_snapshot_age_sec(data, label, now),
    )


def audit_recorded_evidence(
    *,
    manifest_path: Path,
    group_path: Path,
    visibility_path: Path,
    before_path: Path,
    after_path: Path,
    max_snapshot_age_sec: float,
    now: datetime,
) -> PoolReadinessAuditReport:
    """Pre: four recorded JSON evidence files + a manifest; Post: recomputed readiness report.

    Raises PublicHeavyAuditError on any input-contract violation (fail closed).
    """
    manifest = load_public_heavy_manifest(manifest_path)
    group = _build_group(_load_json_object(group_path, "runner-group"))
    visibility = _load_json_object(visibility_path, "repo-visibility")
    before_data = _load_json_object(before_path, "diagnose-before")
    after_data = _load_json_object(after_path, "diagnose-after")
    before = _build_diagnose(before_data, "diagnose-before", now)
    after = _build_diagnose(after_data, "diagnose-after", now)
    _require_ordered(before_data, after_data)
    _require_heavy_backlog(before_data, "diagnose-before")
    _require_heavy_backlog(after_data, "diagnose-after")
    return audit_public_heavy_readiness(
        manifest=manifest,
        runner_group=group,
        repo_visibility_map=visibility,
        diagnose_before=before,
        diagnose_after=after,
        max_snapshot_age_sec=max_snapshot_age_sec,
    )
