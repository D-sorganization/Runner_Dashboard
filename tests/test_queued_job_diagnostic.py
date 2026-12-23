"""Hermetic tests for scripts/queued_job_diagnostic.py (#2897)."""

from __future__ import annotations

import importlib.util
import inspect
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SHARED = Path(__file__).resolve().parents[1] / "shared_scripts"
_SPEC = importlib.util.spec_from_file_location("queued_job_diagnostic", _SHARED / "queued_job_diagnostic.py")
assert _SPEC and _SPEC.loader
diag = importlib.util.module_from_spec(_SPEC)
sys.modules["queued_job_diagnostic"] = diag
_SPEC.loader.exec_module(diag)

pytestmark = pytest.mark.unit

_OCT25 = {
    "utilization": {
        "busy_fraction": 0.577,
        "idle_fraction": 0.387,
        "median_inter_job_gap_seconds": 120,
        "jobs_under_60s_fraction": 0.82,
        "label_and_repo_access_minutes": 82,
    },
    "runners": [
        {"id": 101, "status": "online", "busy": True, "labels": [{"name": "self-hosted"}, {"name": "Linux"}, {"name": "X64"}, {"name": "d-sorg-fleet"}, {"name": "d-sorg-fleet-fast-io"}]},
        {"id": 102, "status": "online", "busy": False, "labels": [{"name": "self-hosted"}, {"name": "Linux"}, {"name": "X64"}, {"name": "d-sorg-fleet"}, {"name": "d-sorg-fleet-fast-io"}]},
        {"id": 103, "status": "online", "busy": True, "labels": [{"name": "self-hosted"}, {"name": "Linux"}, {"name": "X64"}, {"name": "d-sorg-fleet"}, {"name": "d-sorg-fleet-merge-group"}]},
    ],
    "runner_groups": {
        "runner_groups": [
            {"name": "d-sorg-fleet-fast-io", "visibility": "all"},
            {"name": "d-sorg-fleet-restricted", "visibility": "selected", "selected_repositories": [{"name": "Runner_Dashboard"}]},
        ]
    },
    "queued_jobs": [
        {"repo": "Repository_Management", "run_id": 9001, "workflow": "ci", "job": "backend", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet", "d-sorg-fleet-fast-io"]},
        {"repo": "Runner_Dashboard", "run_id": 9002, "workflow": "ci", "job": "frontend", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet", "d-sorg-fleet-fast-io"]},
        {"repo": "Maxwell_Daemon", "run_id": 9003, "workflow": "ci", "job": "tests", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet", "d-sorg-fleet-fast-io"]},
        {"repo": "Some_Fork", "run_id": 9004, "workflow": "ci", "job": "lint", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet", "d-sorg-fleet-restricted"]},
        {"repo": "Runner_Dashboard", "run_id": 9005, "workflow": "merge-group", "job": "merge", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet", "d-sorg-fleet-merge-group"]},
        {"repo": "Runner_Dashboard", "run_id": 9006, "workflow": "ci", "job": "needs-gate", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet"], "blocked_by_needs": True},
        {"repo": "Runner_Dashboard", "run_id": 9007, "workflow": "ci", "job": "concurrency-gate", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet"], "blocked_by_concurrency": True},
        {"repo": "Runner_Dashboard", "run_id": 9008, "workflow": "ci", "job": "bad-label", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet-retired-label"]},
    ],
}


def _analyze() -> dict:
    return diag.analyze_snapshot(
        queued_jobs=_OCT25["queued_jobs"],
        runners=_OCT25["runners"],
        runner_groups=_OCT25["runner_groups"],
        utilization=_OCT25["utilization"],
    )


def test_oct25_classification_and_idle_explanation() -> None:
    report = _analyze()
    c = report["classification_counts"]
    assert c["waiting_for_runner"] >= 2 and c["runner_group_access"] == 1
    assert c["needs_blocked"] == 1 and c["concurrency_blocked"] == 1 and c["unregistered"] == 1
    assert c["busy"] == 1
    idle = report["idle_explanation"]
    assert idle["dominant_cause"] == "inter_job_gap"
    assert abs(idle["explained_idle_fraction"] - 0.387) <= 0.10
    assert idle["label_and_repo_access_minutes"] == 82


def test_f5_gate_oct25_defers_reserved_label() -> None:
    f5 = _analyze()["f5_reserved_merge_group_label"]
    assert f5["proceed"] is False
    assert f5["merge_group_jobs_waiting"] >= 1


def test_runner_group_report_lists_restricted_repos() -> None:
    restricted = next(g for g in _analyze()["runner_groups"] if g["name"] == "d-sorg-fleet-restricted")
    assert "Runner_Dashboard" in restricted["repos_allowed"]
    assert restricted["queued_jobs_waiting"] >= 1


def test_f5_proceeds_when_merge_group_capacity_starved() -> None:
    jobs = [
        {"repo": "Runner_Dashboard", "run_id": 1, "workflow": "merge-group", "job": "merge", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet", "d-sorg-fleet-merge-group"]},
        {"repo": "Runner_Dashboard", "run_id": 2, "workflow": "merge-group", "job": "merge", "labels": ["self-hosted", "Linux", "X64", "d-sorg-fleet", "d-sorg-fleet-merge-group"]},
    ]
    runners = [{"id": 1, "status": "online", "busy": True, "labels": [{"name": "self-hosted"}, {"name": "Linux"}, {"name": "X64"}, {"name": "d-sorg-fleet"}, {"name": "d-sorg-fleet-merge-group"}]}]
    assert diag.analyze_snapshot(queued_jobs=jobs, runners=runners)["f5_reserved_merge_group_label"]["proceed"] is True


def test_analyze_requires_jobs() -> None:
    with pytest.raises(diag.DiagnosticPreconditionError):
        diag.analyze_snapshot(queued_jobs=[], runners=[])


def test_cli_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "jobs.json").write_text(json.dumps(_OCT25["queued_jobs"]), encoding="utf-8")
    (tmp_path / "runners.json").write_text(json.dumps(_OCT25["runners"]), encoding="utf-8")
    assert diag.main(["--queued-jobs", str(tmp_path / "jobs.json"), "--runners", str(tmp_path / "runners.json")]) == 0
    assert "classification_counts" in json.loads(capsys.readouterr().out)


def test_classification_counts_sum_to_job_total() -> None:
    report = _analyze()
    assert report["classification_job_count"] == len(_OCT25["queued_jobs"])
    assert sum(report["classification_counts"].values()) == report["classification_job_count"]


def test_min_queued_precondition_rejects_small_snapshots() -> None:
    with pytest.raises(diag.DiagnosticPreconditionError, match="at least 50"):
        diag.assert_min_queued_jobs(len(_OCT25["queued_jobs"]), minimum=50)


def test_format_findings_comment_includes_table_f5_and_sha() -> None:
    report = _analyze()
    body = diag.format_findings_comment(
        report,
        captured_at_pt="2026-10-27 08:15 PT",
        script_sha="abc1234",
        repos=("Runner_Dashboard", "Repository_Management"),
        api_findings=("org runner-groups: HTTP 403 Resource not accessible by integration",),
    )
    assert "abc1234" in body
    assert "unregistered" in body and "busy" in body
    assert "F5" in body and "#2768" in body
    assert "403" in body
    assert "Runner_Dashboard" in body


def test_api_findings_surface_in_analyze_snapshot() -> None:
    report = diag.analyze_snapshot(
        queued_jobs=_OCT25["queued_jobs"][:2],
        runners=_OCT25["runners"],
        api_findings=["runner-groups lookup returned 403"],
    )
    assert report["api_findings"] == ["runner-groups lookup returned 403"]


def test_cli_min_queued_precondition(tmp_path: Path) -> None:
    (tmp_path / "jobs.json").write_text("[]", encoding="utf-8")
    (tmp_path / "runners.json").write_text("[]", encoding="utf-8")
    assert (
        diag.main(
            [
                "--queued-jobs",
                str(tmp_path / "jobs.json"),
                "--runners",
                str(tmp_path / "runners.json"),
                "--min-queued",
                "1",
            ]
        )
        == 2
    )


def test_bare_fleet_label_classified_as_self_hosted_not_github_hosted() -> None:
    runners = [
        {
            "id": 217,
            "status": "online",
            "busy": False,
            "labels": [{"name": "self-hosted"}, {"name": "Linux"}, {"name": "X64"}, {"name": "d-sorg-fleet"}],
        }
    ]
    jobs = [
        {
            "repo": "Runner_Dashboard",
            "run_id": 40979623189,
            "workflow": "Frontend Tests",
            "job": "Playwright E2E smoke tests",
            "labels": ["d-sorg-fleet-public-heavy"],
        },
        {
            "repo": "Runner_Dashboard",
            "run_id": 40979623190,
            "workflow": "Frontend Tests",
            "job": "frontend-required",
            "labels": ["d-sorg-fleet"],
        },
        {
            "repo": "Runner_Dashboard",
            "run_id": 40979623191,
            "workflow": "Frontend Tests",
            "job": "Vitest + Coverage",
            "labels": ["ubuntu-latest"],
        },
    ]
    report = diag.analyze_snapshot(queued_jobs=jobs, runners=runners)
    by_job = {j["job"]: j for j in report["jobs"]}
    assert by_job["Playwright E2E smoke tests"]["reason"] == "unregistered"
    assert by_job["frontend-required"]["reason"] == "waiting_for_runner"
    assert by_job["Vitest + Coverage"]["reason"] == "github_hosted"


_FULL_LABELS = ["self-hosted", "Linux", "X64", "d-sorg-fleet-fast-io"]


def _runner(*labels: str, status: str = "online", busy: bool = False) -> dict:
    return {"id": 1, "status": status, "busy": busy, "labels": [{"name": label} for label in labels]}


def _one_job(labels: list[str]) -> dict:
    return {"repo": "Runner_Dashboard", "run_id": 1, "workflow": "ci", "job": "j", "labels": labels}


def _reason_for(job_labels: list[str], runners: list[dict]) -> str:
    report = diag.analyze_snapshot(queued_jobs=[_one_job(job_labels)], runners=runners)
    return report["jobs"][0]["reason"]


def test_offline_matching_runner_is_offline_not_label_mismatch() -> None:
    runners = [_runner("self-hosted", "Linux", "X64"), _runner(*_FULL_LABELS, status="offline")]
    assert _reason_for(_FULL_LABELS, runners) == "offline"


def test_never_registered_label_is_unregistered_not_label_mismatch() -> None:
    runners = [_runner("self-hosted", "Linux", "X64")]
    assert _reason_for(["self-hosted", "Linux", "X64", "d-sorg-fleet-retired"], runners) == "unregistered"


def test_registered_but_incompatible_labels_are_label_mismatch() -> None:
    runners = [_runner("d-sorg-fleet-fast-io"), _runner("d-sorg-fleet-merge-group")]
    assert _reason_for(["d-sorg-fleet-fast-io", "d-sorg-fleet-merge-group"], runners) == "label_mismatch"


def test_busy_matching_runner_is_busy_not_waiting_for_runner() -> None:
    assert _reason_for(["self-hosted", "Linux"], [_runner("self-hosted", "Linux", busy=True)]) == "busy"


def test_idle_matching_runner_is_waiting_for_runner() -> None:
    runners = [_runner("self-hosted", "Linux", busy=True), _runner("self-hosted", "Linux")]
    assert _reason_for(["self-hosted", "Linux"], runners) == "waiting_for_runner"


def test_empty_runner_inventory_is_unknown_not_unregistered() -> None:
    assert _reason_for(["self-hosted", "Linux"], []) == "unknown"


@pytest.mark.parametrize(
    "labels",
    [
        pytest.param(None, id="labels-absent"),
        pytest.param([], id="labels-empty"),
        pytest.param(["", ""], id="labels-falsy-entries"),
    ],
)
def test_label_less_job_is_github_hosted_never_unknown(labels: list[str] | None) -> None:
    job: dict = {"repo": "Runner_Dashboard", "run_id": 1, "workflow": "ci", "job": "j"}
    if labels is not None:
        job["labels"] = labels
    report = diag.analyze_snapshot(queued_jobs=[job], runners=[_runner("self-hosted")])
    assert report["jobs"][0]["reason"] == "github_hosted"


_BranchCase = tuple[dict, list[frozenset[str]], list[frozenset[str]], list[frozenset[str]], dict]


def _classify_branch_table() -> list[_BranchCase]:
    """One input per branch of ``classify_job``, so a trace can prove each is reachable."""
    self_hosted = frozenset({"self-hosted", "Linux"})
    fast_io = frozenset({"d-sorg-fleet-fast-io"})
    merge_group = frozenset({"d-sorg-fleet-merge-group"})
    return [
        ({"labels": ["self-hosted"], "blocked_by_needs": True}, [self_hosted], [self_hosted], [self_hosted], {}),
        ({"labels": ["self-hosted"], "blocked_by_concurrency": True}, [self_hosted], [self_hosted], [self_hosted], {}),
        ({"labels": []}, [self_hosted], [self_hosted], [self_hosted], {}),
        ({"labels": [], "job_detail_unavailable": True}, [self_hosted], [self_hosted], [self_hosted], {}),
        ({"labels": ["ubuntu-latest"]}, [self_hosted], [self_hosted], [self_hosted], {}),
        (
            {"labels": ["d-sorg-fleet-restricted"]},
            [self_hosted],
            [self_hosted],
            [self_hosted],
            {"d-sorg-fleet-restricted": {"visibility": "selected", "repos_allowed": ["Repository_Management"]}},
        ),
        ({"labels": ["self-hosted", "Linux"]}, [self_hosted], [self_hosted], [self_hosted], {}),
        ({"labels": ["self-hosted", "Linux"]}, [self_hosted], [self_hosted], [], {}),
        ({"labels": ["self-hosted", "Linux"]}, [self_hosted], [], [], {}),
        ({"labels": ["self-hosted", "Linux"]}, [], [], [], {}),
        ({"labels": ["self-hosted", "Linux", "d-sorg-fleet-retired"]}, [self_hosted], [self_hosted], [self_hosted], {}),
        (
            {"labels": ["d-sorg-fleet-fast-io", "d-sorg-fleet-merge-group"]},
            [fast_io, merge_group],
            [fast_io, merge_group],
            [fast_io, merge_group],
            {},
        ),
    ]


def test_every_classify_job_branch_is_reachable() -> None:
    """A ``return`` in ``classify_job`` that no input can execute is dead code (#5284)."""
    code = diag.classify_job.__code__
    executed: set[int] = set()

    def _tracer(frame: Any, event: str, _arg: Any) -> Any:
        if frame.f_code is not code:
            return None
        if event == "line":
            executed.add(frame.f_lineno)
        return _tracer

    previous = sys.gettrace()
    sys.settrace(_tracer)
    try:
        for job, registered, online, idle, access in _classify_branch_table():
            diag.classify_job(
                {"repo": "Runner_Dashboard", "run_id": 1, "workflow": "ci", "job": "j", **job},
                registered=registered,
                online=online,
                idle=idle,
                access=access,
            )
        # Incomplete joins (#5272) must also be reachable: absence-based
        # branches downgrade to ``unknown`` instead of claiming a reason.
        for job, registered, online, idle, access in _classify_branch_table():
            diag.classify_job(
                {"repo": "Runner_Dashboard", "run_id": 1, "workflow": "ci", "job": "j", **job},
                registered=registered,
                online=online,
                idle=idle,
                access=access,
                snapshot_complete=False,
            )
    finally:
        sys.settrace(previous)

    source_lines, first = inspect.getsourcelines(diag.classify_job)
    returns = {
        first + offset: line.strip()
        for offset, line in enumerate(source_lines)
        if line.strip().startswith("return ClassifiedJob")
    }
    assert len(returns) >= 10, f"expected the full branch table, saw {sorted(returns.values())}"
    assert {line: text for line, text in returns.items() if line not in executed} == {}




def test_offline_runners_are_not_capacity_starvation() -> None:
    label = "d-sorg-fleet-merge-group"
    jobs = [{"repo": "r", "run_id": i, "job": "j", "labels": [label]} for i in range(2)]
    runners = [
        {"status": "offline", "busy": False, "labels": [label]},
        {"status": "online", "busy": False, "labels": ["unrelated"]},
    ]
    utilization = {"idle_fraction": 0.5}
    report = diag.analyze_snapshot(queued_jobs=jobs, runners=runners, utilization=utilization)
    assert report["classification_counts"] == {"offline": 2}
    assert report["f5_reserved_merge_group_label"]["proceed"] is False
    assert report["f5_reserved_merge_group_label"]["merge_group_jobs_waiting"] == 0
    assert report["idle_explanation"]["dominant_cause"] == "label_or_group_access"
