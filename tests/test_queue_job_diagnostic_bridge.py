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


@pytest.mark.parametrize("busy", ["false", 1, 0, float("nan"), float("inf"), None, []])
def test_assess_rejects_non_bool_busy(busy: object) -> None:
    runners = [{"status": "online", "busy": busy, "labels": ["d-sorg-fleet-public-heavy"]}]
    with pytest.raises(TypeError, match="runner busy must be a bool"):
        assess_public_heavy_provisioning(runners, [])  # type: ignore[arg-type]


def test_assess_recomputes_busy_ignoring_forged_fields() -> None:
    runners = [
        {
            "status": "online",
            "busy": False,
            "labels": ["d-sorg-fleet-public-heavy"],
            "busy_runners_with_label": 99,
        }
    ]
    verdict = assess_public_heavy_provisioning(runners, [])
    assert verdict["busy_runners_with_label"] == 0


@pytest.mark.parametrize(
    "labels",
    [
        "d-sorg-fleet-public-heavy",
        [1],
        [True],
        [float("nan")],
        [float("inf")],
        [None],
    ],
)
def test_jobs_for_classification_rejects_malformed_labels(labels: object) -> None:
    with pytest.raises(TypeError, match="sampled job label"):
        jobs_for_classification([{"labels": labels}])  # type: ignore[arg-type]


def test_jobs_for_classification_rejects_non_bool_detail_flag() -> None:
    with pytest.raises(TypeError, match="job_detail_unavailable must be a bool"):
        jobs_for_classification([{"labels": [], "job_detail_unavailable": "false"}])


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


def _fleet_job(labels: list[str]) -> dict:
    return {"repo": "Runner_Dashboard", "run_id": 1, "workflow": "ci", "job": "j", "labels": labels}


def _runner(status: str, busy: bool, labels: list[str]) -> dict:
    return {"id": 1, "status": status, "busy": busy, "labels": [{"name": n} for n in labels]}


def test_classifies_offline_only_with_evidence() -> None:
    runners = [_runner("offline", False, ["self-hosted", "d-sorg-fleet-heavy"])]
    report = build_wait_reason_classification(
        sampled_jobs=[_fleet_job(["self-hosted", "d-sorg-fleet-heavy"])], runners=runners, runner_groups={}
    )
    assert report is not None
    assert report["classification_counts"] == {"offline": 1}
    job = report["job_classifications"][0]
    assert "compatible_offline_runner" in job["evidence"]


def test_classifies_unregistered_when_no_runner_carries_label() -> None:
    runners = [_runner("online", False, ["self-hosted", "d-sorg-fleet"])]
    report = build_wait_reason_classification(
        sampled_jobs=[_fleet_job(["d-sorg-fleet-public-heavy"])], runners=runners, runner_groups={}
    )
    assert report is not None
    assert report["classification_counts"] == {"unregistered": 1}
    assert any(e.startswith("no_registered_runner_with_label:") for e in report["job_classifications"][0]["evidence"])


def test_classifies_label_mismatch_when_labels_split_across_online_runners() -> None:
    runners = [
        _runner("online", False, ["self-hosted", "label-a"]),
        _runner("online", False, ["self-hosted", "label-b", "d-sorg-fleet-x"]),
    ]
    report = build_wait_reason_classification(
        sampled_jobs=[_fleet_job(["self-hosted", "label-a", "label-b"])], runners=runners, runner_groups={}
    )
    assert report is not None
    assert report["classification_counts"] == {"label_mismatch": 1}
    assert "labels_registered_but_split" in report["job_classifications"][0]["evidence"]


def test_classifies_busy_when_only_compatible_online_runners_are_busy() -> None:
    runners = [_runner("online", True, ["self-hosted", "d-sorg-fleet"])]
    report = build_wait_reason_classification(
        sampled_jobs=[_fleet_job(["d-sorg-fleet"])], runners=runners, runner_groups={}
    )
    assert report is not None
    assert report["classification_counts"] == {"busy": 1}
    assert "compatible_online_busy_runner" in report["job_classifications"][0]["evidence"]


def test_incomplete_snapshot_never_claims_absence_based_reasons() -> None:
    runners = [_runner("online", False, ["self-hosted", "d-sorg-fleet"])]
    report = build_wait_reason_classification(
        sampled_jobs=[_fleet_job(["d-sorg-fleet-public-heavy"])],
        runners=runners,
        runner_groups={},
        snapshot_complete=False,
    )
    assert report is not None
    assert report["snapshot_complete"] is False
    assert report["classification_counts"] == {"unknown": 1}
    assert "incomplete_snapshot" in report["job_classifications"][0]["evidence"]


def test_assess_separates_registered_offline_and_online_with_label() -> None:
    runners = [
        _runner("offline", False, ["d-sorg-fleet-public-heavy"]),
        _runner("online", True, ["self-hosted"]),
    ]
    verdict = assess_public_heavy_provisioning(runners, [])
    assert verdict["registered_runners_with_label"] == 1
    assert verdict["offline_runners_with_label"] == 1
    assert verdict["online_runners_with_label"] == 0


def test_incomplete_runner_groups_skips_access_check() -> None:
    findings: list[str] = []
    groups = {
        "runner_groups": [{"name": "d-sorg-fleet-public-heavy", "visibility": "selected"}],
    }
    from queue_job_diagnostic_bridge import _runner_groups_for_classification  # noqa: PLC0415

    assert _runner_groups_for_classification(groups, findings) == {}
    assert findings
