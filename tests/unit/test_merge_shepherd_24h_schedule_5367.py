"""FC-027 (#5367): the 24h checker must be scheduled, and the run-age
threshold must not starve a 20-minute cron lane.

Evidence on #5367: 118 of 477 scheduled shepherd runs failed since
2026-12-19, sampled failures exiting 4 with ``queue_stale: 16.0m>=10.0m``
while the cron interval is 20 minutes — so ordinary bulk-queue waits
refused the pass before it ever scanned. The checker existed with unit
tests but no workflow scheduled it, so the alarm never ran.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"
_ROUTING_POLICY = _REPO_ROOT / "config" / "workflow_runner_routing_policy.json"
sys.path.insert(0, str(_REPO_ROOT / "backend"))
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

from coordination.merge_shepherd_pass import (  # noqa: E402
    RUN_AGE_MAX_MINUTES,
    judge_run_age_clock,
)

CHECK_WORKFLOW = _WORKFLOWS / "merge-shepherd-24h-check.yml"
SHEPHERD_WORKFLOW = _WORKFLOWS / "merge-shepherd.yml"
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _triggers(data: dict) -> dict:
    triggers = data.get(True) or data.get("on") or {}
    assert isinstance(triggers, dict)
    return triggers


def _cron_interval_minutes(workflow: Path) -> int:
    data = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    schedule = _triggers(data)["schedule"]
    assert schedule, "shepherd workflow must keep a schedule"
    cron = str(schedule[0]["cron"])
    match = re.fullmatch(r"\*/(\d+) \* \* \* \*", cron)
    assert match, f"expected a */N cron, got {cron!r}"
    return int(match.group(1))


def test_24h_checker_is_scheduled_in_a_workflow() -> None:
    assert CHECK_WORKFLOW.is_file(), "no workflow schedules check_merge_shepherd_24h.py (#5367)"
    data = yaml.safe_load(CHECK_WORKFLOW.read_text(encoding="utf-8"))
    triggers = _triggers(data)
    assert triggers.get("schedule"), "checker workflow needs a schedule trigger"
    assert "workflow_dispatch" in triggers

    text = CHECK_WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/check_merge_shepherd_24h.py" in text
    # Read-only alarm: it must be able to list/read shepherd runs, nothing more.
    permissions = data.get("permissions") or {}
    assert permissions.get("actions") == "read"
    assert permissions.get("contents") == "read"
    # Hygiene invariants for every workflow (tests/test_workflow_hygiene.py):
    assert "concurrency" in data
    for job in (data.get("jobs") or {}).values():
        assert isinstance(job.get("timeout-minutes"), int)


def test_checker_workflow_routes_to_the_fleet_not_a_hosted_runner() -> None:
    """local-only-runner-guard rejects hosted routing: this repo is fleet-only."""
    data = yaml.safe_load(CHECK_WORKFLOW.read_text(encoding="utf-8"))
    jobs = data.get("jobs") or {}
    assert jobs
    for job_id, job in jobs.items():
        runs_on = job.get("runs-on")
        values = [runs_on] if isinstance(runs_on, str) else list(runs_on or [])
        routing = " ".join(str(value) for value in values).strip()
        assert not re.fullmatch(r"(ubuntu|macos|windows)(-latest|-\d+)?", routing), (
            f"{job_id} runs on hosted runner {routing!r}; local-only-runner-guard rejects it"
        )
        assert "d-sorg-fleet" in routing or "self-hosted" in routing, (
            f"{job_id} must route to a d-sorg-fleet label, got {routing!r}"
        )


def test_checker_workflow_is_classified_as_bulk_in_routing_policy() -> None:
    """Every workflow must declare a routing tier in workflow_runner_routing_policy.json."""
    policy = json.loads(_ROUTING_POLICY.read_text(encoding="utf-8"))
    bulk_workflows = policy["workflow_classes"]["bulk"]["workflows"]
    assert CHECK_WORKFLOW.name in bulk_workflows, (
        f"{CHECK_WORKFLOW.name} must be classified under bulk in {_ROUTING_POLICY.name}"
    )


def test_run_age_threshold_covers_one_cron_interval() -> None:
    interval = _cron_interval_minutes(SHEPHERD_WORKFLOW)
    assert RUN_AGE_MAX_MINUTES >= interval, (
        f"threshold {RUN_AGE_MAX_MINUTES}m < cron interval {interval}m: "
        "ordinary queue waits refuse the pass before scanning (#5367)"
    )


def test_the_16_minute_queue_wait_from_5367_is_now_eligible() -> None:
    verdict = judge_run_age_clock(enqueued_at=_NOW - timedelta(minutes=16), now=_NOW)
    assert verdict.eligible is True


def test_a_run_older_than_one_cron_interval_still_refuses() -> None:
    verdict = judge_run_age_clock(enqueued_at=_NOW - timedelta(minutes=RUN_AGE_MAX_MINUTES), now=_NOW)
    assert verdict.status == "queue_stale"
    assert verdict.eligible is False


def test_run_age_threshold_covers_two_cron_intervals() -> None:
    """Live queue waits on the bulk lane exceeded one interval (#5367 follow-up).

    Measured 2026-12-25: runs 51850083019 / 51856948866 / 51859096366 waited
    21.3m / 26.9m / 28.4m from creation to job start, so a one-interval
    (20m) threshold still refused them as ``queue_stale`` before scanning,
    while successful runs waited 0.9-8.6m. Two intervals absorbs the
    observed waits; decisions are still made fresh at execution.
    """
    interval = _cron_interval_minutes(SHEPHERD_WORKFLOW)
    assert RUN_AGE_MAX_MINUTES >= 2 * interval, (
        f"threshold {RUN_AGE_MAX_MINUTES}m < two cron intervals ({2 * interval}m): "
        "measured 28.4m bulk-lane queue waits still refuse before scanning (#5367)"
    )


def test_the_measured_28_minute_queue_wait_is_now_eligible() -> None:
    verdict = judge_run_age_clock(enqueued_at=_NOW - timedelta(minutes=28.4), now=_NOW)
    assert verdict.eligible is True


def test_judge_run_age_clock_rejects_invalid_max_age() -> None:
    """Design by Contract: bool/NaN/inf/wrong-type/out-of-range must fail closed.

    NaN currently compares False against every bound (fail-open eligible)
    and ``inf`` disables the guard entirely, so both must raise like the
    existing negative-value check instead of silently passing a stale run.
    """
    import pytest

    for bad in (True, float("nan"), float("inf"), "20", -1.0, 1441.0):
        with pytest.raises((TypeError, ValueError)):
            judge_run_age_clock(enqueued_at=_NOW, now=_NOW, max_age_minutes=bad)  # type: ignore[arg-type]
