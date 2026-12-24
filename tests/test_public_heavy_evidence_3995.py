"""Unit tests for the #3995 recorded-evidence loader (backend/fleet/public_heavy_evidence.py)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from backend.fleet.public_heavy_evidence import audit_recorded_evidence
from backend.fleet.public_heavy_visibility_audit import PoolReadinessAuditReport, PublicHeavyAuditError

MANIFEST = Path(__file__).resolve().parent.parent / "config" / "public_repo_heavy_jobs.json"
POOL = "d-sorg-fleet-public-heavy"
REPO = "D-sorganization/Runner_Dashboard"
NOW = datetime(2026, 12, 23, 18, 5, tzinfo=UTC)


def _evidence() -> dict[str, dict[str, Any]]:
    snapshot: dict[str, Any] = {
        "online_runners_with_label": 2,
        "label_mismatch_count": 0,
        "matched_pool": None,
        "serving_pools": [POOL],
        "generated_at": "2026-12-23T18:04:00Z",
    }
    return {
        "group": {
            "name": POOL,
            "visibility": "selected",
            "allows_public_repositories": True,
            "environment": "ci-self-hosted-heavy-public",
            "selected_repositories": [REPO],
        },
        "visibility": {REPO: False},
        "before": {**snapshot, "label_mismatch_count": 12},
        "after": dict(snapshot),
    }


def _audit(tmp_path: Path, evidence: dict[str, dict[str, Any]]) -> PoolReadinessAuditReport:
    paths = {name: tmp_path / f"{name}.json" for name in evidence}
    for name, payload in evidence.items():
        paths[name].write_text(json.dumps(payload), encoding="utf-8")
    return audit_recorded_evidence(
        manifest_path=MANIFEST,
        group_path=paths["group"],
        visibility_path=paths["visibility"],
        before_path=paths["before"],
        after_path=paths["after"],
        max_snapshot_age_sec=300.0,
        now=NOW,
    )


def test_recorded_evidence_recomputes_a_passing_report(tmp_path: Path) -> None:
    report = _audit(tmp_path, _evidence())
    assert report.passed is True
    assert report.label_mismatch_drop == 12


@pytest.mark.parametrize(
    ("record", "field", "value", "code"),
    [
        ("group", "passed", True, "UNEXPECTED_FIELDS"),
        ("after", "provisioning_verdict", "provisioned", "UNEXPECTED_FIELDS"),
        ("group", "selected_repositories", REPO, "INVALID_INPUT"),
        ("after", "generated_at", "2026-12-23T18:04:00", "INVALID_TIMESTAMP"),
        ("after", "generated_at", "2026-12-23T19:00:00Z", "INVALID_TIMESTAMP"),
    ],
)
def test_malformed_evidence_fails_closed(tmp_path: Path, record: str, field: str, value: Any, code: str) -> None:
    evidence = _evidence()
    evidence[record][field] = value
    with pytest.raises(PublicHeavyAuditError) as caught:
        _audit(tmp_path, evidence)
    assert caught.value.code == code


@pytest.mark.parametrize(("record", "field"), [("group", "environment"), ("after", "label_mismatch_count")])
def test_missing_raw_field_fails_closed(tmp_path: Path, record: str, field: str) -> None:
    evidence = _evidence()
    del evidence[record][field]
    with pytest.raises(PublicHeavyAuditError) as caught:
        _audit(tmp_path, evidence)
    assert caught.value.code == "INVALID_INPUT"
