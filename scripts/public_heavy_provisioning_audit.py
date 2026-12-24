#!/usr/bin/env python3
"""Offline provisioning audit CLI for the d-sorg-fleet-public-heavy pool (#3995).

Wires the verdict rules in backend/fleet/public_heavy_visibility_audit.py to a
runnable entry point: an operator records the runner-group policy from the
GitHub org settings plus two GET /api/queue/diagnose snapshots (before/after
the pool was provisioned), then this script recomputes the readiness verdict
from those raw fields. Nothing here trusts a verdict-shaped input field.

Exit codes: 0 = audit passed, 1 = violations found, 2 = contract/input error.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.fleet.public_heavy_visibility_audit import (  # noqa: E402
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
DIAGNOSE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "online_runners_with_label",
        "label_mismatch_count",
        "matched_pool",
        "serving_pools",
        "snapshot_age_sec",
        "generated_at",
    }
)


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


def _as_tuple(data: dict[str, Any], key: str, label: str) -> tuple[str, ...]:
    value = data.get(key)
    if isinstance(value, list):
        data[key] = tuple(str(item) for item in value)
        return data[key]  # type: ignore[return-value]
    if not isinstance(value, tuple):
        raise PublicHeavyAuditError("INVALID_INPUT", f"{label}.{key} must be a JSON array of strings")
    return value


def _build_group(data: dict[str, Any]) -> RunnerGroupPolicySnapshot:
    _require_known_fields(data, GROUP_FIELDS, "runner-group")
    payload = dict(data)
    _as_tuple(payload, "selected_repositories", "runner-group")
    try:
        return RunnerGroupPolicySnapshot(**payload)
    except (TypeError, PublicHeavyAuditError) as exc:
        if isinstance(exc, PublicHeavyAuditError):
            raise
        raise PublicHeavyAuditError("INVALID_INPUT", f"runner-group record is malformed: {exc}") from exc


def _parse_timestamp(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise PublicHeavyAuditError("INVALID_TIMESTAMP", f"{label} must be a non-empty ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise PublicHeavyAuditError("INVALID_TIMESTAMP", f"{label} is not ISO-8601: {value!r}") from exc
    if parsed.tzinfo is None:
        raise PublicHeavyAuditError("INVALID_TIMESTAMP", f"{label} must be timezone-aware: {value!r}")
    return parsed.astimezone(UTC)


def _build_diagnose(data: dict[str, Any], label: str, now: datetime) -> DiagnoseSnapshot:
    _require_known_fields(data, DIAGNOSE_FIELDS, label)
    payload = dict(data)
    _as_tuple(payload, "serving_pools", label)
    generated_at = payload.pop("generated_at", None)
    if "snapshot_age_sec" not in payload and generated_at is not None:
        stamp = _parse_timestamp(generated_at, f"{label}.generated_at")
        age = (now - stamp).total_seconds()
        if not math.isfinite(age) or age < 0.0:
            raise PublicHeavyAuditError(
                "INVALID_TIMESTAMP",
                f"{label}.generated_at is in the future relative to --now: {generated_at!r}",
            )
        payload["snapshot_age_sec"] = age
    try:
        return DiagnoseSnapshot(**payload)
    except TypeError as exc:
        raise PublicHeavyAuditError("INVALID_INPUT", f"{label} record is malformed: {exc}") from exc


def audit(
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
    before = _build_diagnose(_load_json_object(before_path, "diagnose-before"), "diagnose-before", now)
    after = _build_diagnose(_load_json_object(after_path, "diagnose-after"), "diagnose-after", now)
    return audit_public_heavy_readiness(
        manifest=manifest,
        runner_group=group,
        repo_visibility_map=visibility,
        diagnose_before=before,
        diagnose_after=after,
        max_snapshot_age_sec=max_snapshot_age_sec,
    )


def _render_text(report: PoolReadinessAuditReport) -> str:
    status = "PASS" if report.passed else "FAIL"
    lines = [
        f"{status} pool={report.pool_name} environment={report.environment}",
        f"online_runners_with_label={report.online_runners_with_label} "
        f"label_mismatch_drop={report.label_mismatch_drop}",
    ]
    lines += [f"  violation {code}" for code in report.violations]
    return "\n".join(lines)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--manifest", type=Path, default=_REPO_ROOT / "config" / "public_repo_heavy_jobs.json")
    parser.add_argument("--runner-group", type=Path, required=True)
    parser.add_argument("--repo-visibility", type=Path, required=True)
    parser.add_argument("--diagnose-before", type=Path, required=True)
    parser.add_argument("--diagnose-after", type=Path, required=True)
    parser.add_argument("--max-snapshot-age-sec", type=float, default=300.0)
    parser.add_argument("--now", default=None, help="Override 'now' (ISO-8601, tz-aware) for generated_at math")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        now = _parse_timestamp(args.now, "--now") if args.now else datetime.now(UTC)
        report = audit(
            manifest_path=args.manifest,
            group_path=args.runner_group,
            visibility_path=args.repo_visibility,
            before_path=args.diagnose_before,
            after_path=args.diagnose_after,
            max_snapshot_age_sec=args.max_snapshot_age_sec,
            now=now,
        )
    except PublicHeavyAuditError as exc:
        print(f"ERROR {exc.code}: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(report.to_json())
    else:
        print(_render_text(report))
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
