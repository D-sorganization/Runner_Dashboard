#!/usr/bin/env python3
"""Offline provisioning audit CLI for the d-sorg-fleet-public-heavy pool (#3995).

Wires the evidence loader (backend/fleet/public_heavy_evidence.py) and verdict
rules (backend/fleet/public_heavy_visibility_audit.py) to a runnable entry
point: an operator records the runner-group policy from the GitHub org settings
plus two GET /api/queue/diagnose snapshots (before/after the pool was
provisioned), then this script recomputes the readiness verdict from those raw
fields. Nothing here trusts a verdict-shaped input field.

Exit codes: 0 = audit passed, 1 = violations found, 2 = contract/input error.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.fleet.public_heavy_evidence import audit_recorded_evidence, parse_timestamp  # noqa: E402
from backend.fleet.public_heavy_visibility_audit import (  # noqa: E402
    PoolReadinessAuditReport,
    PublicHeavyAuditError,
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
        now = parse_timestamp(args.now, "--now") if args.now else datetime.now(UTC)
        report = audit_recorded_evidence(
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
