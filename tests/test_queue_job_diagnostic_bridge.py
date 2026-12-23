"""Unit tests for queue_job_diagnostic_bridge (#2897)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from queue_job_diagnostic_bridge import (  # noqa: E402
    assess_public_heavy_provisioning,
    build_wait_reason_classification,
    jobs_for_classification,
    policy_provisioning_snapshot,
)

pytestmark = pytest.mark.unit


def test_jobs_for_classification_maps_diagnose_samples() -> None:
    mapped = jobs_for_classification(
        [
            {
                "repo": "Runner_Dashboard",
                "run_id": 99,
                "workflow": "Frontend Tests",
                "job": "Playwright E2E smoke tests",
                "labels": ["d-sorg-fleet-public-heavy"],
            }
        ]
    )
    assert mapped[0]["repo"] == "Runner_Dashboard"
    assert mapped[0]["labels"] == ["d-sorg-fleet-public-heavy"]


def test_build_wait_reason_classification_public_heavy_mismatch() -> None:
    runners = [
        {
            "id": 1,
            "status": "online",
            "busy": False,
            "labels": [{"name": "self-hosted"}, {"name": "d-sorg-fleet"}],
        }
    ]
    sampled = [
        {
            "repo": "Runner_Dashboard",
            "run_id": 1,
            "workflow": "Frontend Tests",
            "job": "Playwright E2E smoke tests",
            "labels": ["d-sorg-fleet-public-heavy"],
        }
    ]
    report = build_wait_reason_classification(sampled_jobs=sampled, runners=runners, runner_groups={})
    assert report is not None
    assert report["classification_counts"]["unregistered"] == 1


def test_build_wait_reason_classification_requires_runner_inventory() -> None:
    sampled = [
        {
            "repo": "Runner_Dashboard",
            "run_id": 1,
            "workflow": "Frontend Tests",
            "job": "Playwright E2E smoke tests",
            "labels": ["d-sorg-fleet-public-heavy"],
        }
    ]
    report = build_wait_reason_classification(
        sampled_jobs=sampled,
        runners=[],
        runner_groups={},
        runner_inventory_error="Incomplete runner inventory: fetched 3 of 90 runners",
    )
    assert report is None


def test_build_wait_reason_classification_requires_capacity_evidence() -> None:
    """An empty runner snapshot is no capacity snapshot: classify nothing (#5272)."""
    sampled = [
        {
            "repo": "Runner_Dashboard",
            "run_id": 1,
            "workflow": "Frontend Tests",
            "job": "Playwright E2E smoke tests",
            "labels": ["d-sorg-fleet-public-heavy"],
        }
    ]
    assert build_wait_reason_classification(sampled_jobs=sampled, runners=[], runner_groups={}) is None
    # Non-dict records are filtered before classification, leaving no evidence either.
    assert build_wait_reason_classification(sampled_jobs=sampled, runners=[None], runner_groups={}) is None  # type: ignore[list-item]
    # Records without any capacity-evidence field (status/labels/busy) are not
    # usable either: they must not prove unregistered/offline separation.
    assert build_wait_reason_classification(sampled_jobs=sampled, runners=[{}], runner_groups={}) is None
    assert build_wait_reason_classification(sampled_jobs=sampled, runners=[{"bogus": 1}], runner_groups={}) is None
    assert build_wait_reason_classification(sampled_jobs=sampled, runners=[{"status": 1}], runner_groups={}) is None  # type: ignore[dict-item]


def test_policy_provisioning_snapshot_reads_public_heavy_config() -> None:
    snap = policy_provisioning_snapshot([])
    assert snap["group_label"] == "d-sorg-fleet-public-heavy"
    assert snap["online_runners_with_label"] == 0
    assert snap["workflow_jobs"]


def test_assess_recomputes_verdict_ignoring_forged_fields() -> None:
    runners = [
        {
            "status": "online",
            "labels": [{"name": "d-sorg-fleet"}],
            "online_runners_with_label": 42,
            "provisioning_verdict": "provisioned",
        }
    ]
    jobs = [{"labels": ["d-sorg-fleet-public-heavy"], "wait_reason": "waiting"}]
    verdict = assess_public_heavy_provisioning(runners, jobs)
    assert verdict["online_runners_with_label"] == 0
    assert verdict["queued_jobs_requiring_label"] == 1
    assert verdict["provisioning_verdict"] == "starved"
    assert verdict["meets_issue_criterion"] is False


def test_assess_provisioned_when_online_runner_carries_label() -> None:
    runners = [{"status": "online", "labels": ["self-hosted", "d-sorg-fleet-public-heavy"]}]
    verdict = assess_public_heavy_provisioning(runners, [])
    assert verdict["online_runners_with_label"] == 1
    assert verdict["provisioning_verdict"] == "provisioned"
    assert verdict["meets_issue_criterion"] is True


def test_assess_awaiting_demand_when_no_jobs_queued() -> None:
    verdict = assess_public_heavy_provisioning([], [{"labels": ["d-sorg-fleet"]}])
    assert verdict["provisioning_verdict"] == "awaiting_demand"
    assert verdict["queued_jobs_requiring_label"] == 0


@pytest.mark.parametrize(
    "runners",
    [
        "not-a-list",
        [42],
        [{"status": 1, "labels": []}],
        [{"status": "online", "labels": "d-sorg-fleet-public-heavy"}],
        [{"status": "online", "labels": [True]}],
        [{"status": "online", "labels": [{"name": 3.5}]}],
        [{"status": "online", "labels": [float("nan")]}],
        [{"status": "online", "labels": [float("inf")]}],
    ],
)
def test_assess_rejects_invalid_runner_inventory(runners: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        assess_public_heavy_provisioning(runners, [])  # type: ignore[arg-type]


def test_assess_rejects_invalid_queued_jobs() -> None:
    with pytest.raises((TypeError, ValueError)):
        assess_public_heavy_provisioning([], [{"labels": [1]}])


def test_snapshot_exposes_recomputed_provisioning_verdict() -> None:
    snap = policy_provisioning_snapshot([])
    assert snap["provisioning_verdict"] == "awaiting_demand"
    assert snap["meets_issue_criterion"] is False
    ready = policy_provisioning_snapshot([{"status": "online", "labels": [{"name": "d-sorg-fleet-public-heavy"}]}])
    assert ready["provisioning_verdict"] == "provisioned"
    assert ready["meets_issue_criterion"] is True


def test_snapshot_starved_when_demand_and_no_online_runner() -> None:
    snap = policy_provisioning_snapshot([], [{"labels": ["d-sorg-fleet-public-heavy"]}])
    assert snap["provisioning_verdict"] == "starved"
    assert snap["queued_jobs_requiring_label"] == 1
    assert snap["online_runners_with_label"] == 0
    assert snap["meets_issue_criterion"] is False


def test_snapshot_ignores_forged_verdict_fields() -> None:
    snap = policy_provisioning_snapshot(
        [{"status": "offline", "labels": ["d-sorg-fleet-public-heavy"], "provisioning_verdict": "provisioned"}],
        [],
    )
    assert snap["provisioning_verdict"] == "awaiting_demand"
    assert snap["online_runners_with_label"] == 0


@pytest.mark.parametrize(
    "runners",
    [
        [{"status": "online", "labels": [1]}],
        [{"status": "online", "labels": "d-sorg-fleet-public-heavy"}],
        [{"status": 1, "labels": []}],
    ],
)
def test_snapshot_rejects_malformed_runner_inventory(runners: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        policy_provisioning_snapshot(runners)  # type: ignore[arg-type]


def test_incomplete_runner_groups_skips_access_check() -> None:
    findings: list[str] = []
    groups = {
        "runner_groups": [{"name": "d-sorg-fleet-public-heavy", "visibility": "selected"}],
    }
    from queue_job_diagnostic_bridge import _runner_groups_for_classification  # noqa: PLC0415

    assert _runner_groups_for_classification(groups, findings) == {}
    assert findings
