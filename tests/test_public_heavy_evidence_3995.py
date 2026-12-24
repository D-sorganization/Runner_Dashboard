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


def _diagnose(*, online: int, heavy_jobs: int, generated_at: str) -> dict[str, Any]:
    """The fields of a recorded ``GET /api/queue/diagnose`` response the loader reads."""
    jobs = [{"repo": "Runner_Dashboard", "run_id": n, "job": "e2e", "labels": [POOL]} for n in range(heavy_jobs)]
    return {
        "sampled_jobs": [{**job, "runner_group_name": None} for job in jobs],
        "pick_runner_misconfig": [] if online else [{**job, "missing_labels": [POOL]} for job in jobs],
        "errors": {"runner_inventory": None, "job_details": [], "provisioning": None},
        "workflow_label_policy": {
            "group_label": POOL,
            "online_runners_with_label": online,
            "provisioning_verdict": "provisioned",
        },
        "queue_snapshot": {
            "data_source": "live",
            "complete": True,
            "generated_at": generated_at,
            "sample_truncated": False,
        },
        "generated_at": generated_at,
    }


def _evidence() -> dict[str, dict[str, Any]]:
    return {
        "group": {
            "name": POOL,
            "visibility": "selected",
            "allows_public_repositories": True,
            "environment": "ci-self-hosted-heavy-public",
            "selected_repositories": [REPO],
        },
        "visibility": {REPO: False},
        "before": _diagnose(online=0, heavy_jobs=12, generated_at="2026-12-23T18:03:00+00:00"),
        "after": _diagnose(online=2, heavy_jobs=1, generated_at="2026-12-23T18:04:00+00:00"),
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
        ("after", "label_mismatch_count", 0, "UNEXPECTED_FIELDS"),
        ("group", "selected_repositories", REPO, "INVALID_INPUT"),
        ("group", "selected_repositories", [None, 1], "INVALID_INPUT"),
        ("after", "workflow_label_policy", None, "INVALID_INPUT"),
        ("after", "pick_runner_misconfig", {}, "INVALID_INPUT"),
        ("after", "pick_runner_misconfig", [None], "INVALID_INPUT"),
        ("after", "sampled_jobs", [{"labels": [1]}], "INVALID_INPUT"),
        ("after", "sampled_jobs", [{"labels": [POOL], "runner_group_name": 7}], "INVALID_INPUT"),
        ("after", "errors", {}, "INVALID_INPUT"),
        ("after", "queue_snapshot", None, "INVALID_INPUT"),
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


@pytest.mark.parametrize(
    ("record", "field"), [("group", "environment"), ("after", "pick_runner_misconfig"), ("after", "queue_snapshot")]
)
def test_missing_raw_field_fails_closed(tmp_path: Path, record: str, field: str) -> None:
    evidence = _evidence()
    del evidence[record][field]
    with pytest.raises(PublicHeavyAuditError) as caught:
        _audit(tmp_path, evidence)
    assert caught.value.code == "INVALID_INPUT"


@pytest.mark.parametrize(
    ("field", "value"),
    [("runner_inventory", "HTTP 502"), ("provisioning", "bad label"), ("job_details", ["repo#1: timeout"])],
)
def test_degraded_snapshot_is_refused(tmp_path: Path, field: str, value: Any) -> None:
    """A degraded response reports an empty misconfig list, which must not read as zero mismatches."""
    evidence = _evidence()
    evidence["after"]["errors"][field] = value
    with pytest.raises(PublicHeavyAuditError) as caught:
        _audit(tmp_path, evidence)
    assert caught.value.code == "INCOMPLETE_SNAPSHOT"


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("data_source", "unavailable", "INCOMPLETE_SNAPSHOT"),
        ("data_source", "stale", "INCOMPLETE_SNAPSHOT"),
        ("data_source", "partial", "INCOMPLETE_SNAPSHOT"),
        ("data_source", None, "INCOMPLETE_SNAPSHOT"),
        ("data_source", ["live"], "INCOMPLETE_SNAPSHOT"),
        ("complete", False, "INCOMPLETE_SNAPSHOT"),
        ("complete", 1, "INCOMPLETE_SNAPSHOT"),
        ("sample_truncated", True, "INCOMPLETE_SNAPSHOT"),
        ("sample_truncated", None, "INCOMPLETE_SNAPSHOT"),
        ("generated_at", None, "INVALID_TIMESTAMP"),
        ("generated_at", "2026-12-23T18:03:00+00:00", "SNAPSHOT_ORDER"),
    ],
)
def test_unproven_queue_data_is_refused(tmp_path: Path, field: str, value: Any, code: str) -> None:
    evidence = _evidence()
    evidence["after"]["queue_snapshot"][field] = value
    with pytest.raises(PublicHeavyAuditError) as caught:
        _audit(tmp_path, evidence)
    assert caught.value.code == code


def test_snapshot_age_counts_from_the_queue_data(tmp_path: Path) -> None:
    """Old queue data in a fresh response is still old."""
    evidence = _evidence()
    evidence["before"]["queue_snapshot"]["generated_at"] = "2026-12-23T17:00:00+00:00"
    assert _audit(tmp_path, evidence).violations == ("STALE_DIAGNOSE_SNAPSHOT",)


def test_only_public_heavy_mismatches_are_counted(tmp_path: Path) -> None:
    evidence = _evidence()
    evidence["after"]["pick_runner_misconfig"] = [{"labels": ["d-sorg-fleet-gpu"]}]
    assert _audit(tmp_path, evidence).passed is True
    evidence["after"]["pick_runner_misconfig"].append({"labels": [POOL, "extra"]})
    assert _audit(tmp_path, evidence).violations == ("LABEL_MISMATCH_NOT_DROPPED",)


def test_heavy_job_in_the_generic_runner_group_is_flagged(tmp_path: Path) -> None:
    evidence = _evidence()
    evidence["after"]["sampled_jobs"] = [{"labels": [POOL], "runner_group_name": "d-sorg-fleet"}]
    assert _audit(tmp_path, evidence).violations == ("FORBIDDEN_RELABEL_WORKAROUND",)
