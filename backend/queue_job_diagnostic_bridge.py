"""Bridge to shared_scripts/queued_job_diagnostic.py for dashboard routes (#2897)."""

from __future__ import annotations

import importlib.util
import json
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PUBLIC_HEAVY_POLICY = _REPO_ROOT / "config" / "public_repo_heavy_jobs.json"


@lru_cache(maxsize=1)
def diagnostic_module() -> Any:
    """Load the shared queued-job diagnostic module from disk."""
    script = _REPO_ROOT / "shared_scripts" / "queued_job_diagnostic.py"
    spec = importlib.util.spec_from_file_location("queued_job_diagnostic", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load queued job diagnostic from {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("queued_job_diagnostic", module)
    spec.loader.exec_module(module)
    return module


def jobs_for_classification(sampled_jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize /api/queue/diagnose job samples for ``classify_job``.

    Labels go through the same strict shape check as the provisioning
    verdict (a bare string or non-string entry is a contract violation,
    never stringified or exploded into characters), and
    ``job_detail_unavailable`` must be a strict bool when present.
    """
    out: list[dict[str, Any]] = []
    for job in sampled_jobs:
        if not isinstance(job, dict):
            raise TypeError("sampled job must be a dict")
        detail_unavailable = job.get("job_detail_unavailable", False)
        if not isinstance(detail_unavailable, bool):
            raise TypeError("job_detail_unavailable must be a bool")
        out.append(
            {
                "repo": str(job.get("repo") or "unknown"),
                "run_id": job.get("run_id", 0),
                "workflow": str(job.get("workflow") or ""),
                "job": str(job.get("job") or "unknown"),
                "labels": _validated_label_names(job, kind="sampled job"),
                "job_detail_unavailable": detail_unavailable,
            }
        )
    return out


def load_public_heavy_policy() -> dict[str, Any]:
    """Return config/public_repo_heavy_jobs.json (empty dict on failure)."""
    try:
        data = json.loads(_PUBLIC_HEAVY_POLICY.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except OSError:
        return {}


def _validated_label_names(record: dict[str, Any], *, kind: str) -> list[str]:
    """Return label names from a runner/job record, rejecting malformed shapes.

    Precondition: ``record`` is a dict (enforced by callers). ``bool`` is
    rejected explicitly because it is an ``int`` subclass in Python, and
    non-string scalars (including NaN/inf floats) are not label names.
    """
    labels = record.get("labels", []) or []
    if isinstance(labels, (str, bytes)) or not isinstance(labels, (list, tuple)):
        raise TypeError(f"{kind} labels must be a list, got {type(labels).__name__}")
    names: list[str] = []
    for label in labels:
        if isinstance(label, bool):
            raise TypeError(f"{kind} label must be a string, got bool")
        if isinstance(label, dict):
            name = label.get("name")
            if not isinstance(name, str):
                raise TypeError(f"{kind} label dict must carry a string name")
            names.append(name)
        elif isinstance(label, str):
            names.append(label)
        else:
            raise TypeError(f"{kind} label must be a string, got {type(label).__name__}")
    return names


def assess_public_heavy_provisioning(
    runners: list[dict[str, Any]],
    queued_jobs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Recompute the #3995 provisioning verdict from raw inventory records.

    Any precomputed verdict/count fields on the records are ignored: the
    online-with-label count and queued demand are derived solely from each
    record's ``status``/``labels``/``busy``. Raises ``TypeError``/``ValueError`` on
    malformed inventory (wrong types, bools in int/string fields, non-bool
    ``busy``, non-finite/non-string labels).
    """
    if isinstance(runners, (str, bytes)) or not isinstance(runners, list):
        raise TypeError(f"runners must be a list, got {type(runners).__name__}")
    jobs = [] if queued_jobs is None else queued_jobs
    if isinstance(jobs, (str, bytes)) or not isinstance(jobs, list):
        raise TypeError(f"queued_jobs must be a list, got {type(jobs).__name__}")
    policy = load_public_heavy_policy()
    group_label = policy.get("group_label")
    if not isinstance(group_label, str) or not group_label:
        raise ValueError("public-heavy policy is missing a string group_label")
    online_with_label = 0
    registered_with_label = 0
    offline_with_label = 0
    busy_with_label = 0
    for runner in runners:
        if not isinstance(runner, dict):
            raise TypeError(f"runner record must be a dict, got {type(runner).__name__}")
        status = runner.get("status")
        if status is not None and not isinstance(status, str):
            raise TypeError("runner status must be a string")
        busy = runner.get("busy", False)
        if not isinstance(busy, bool):
            raise TypeError("runner busy must be a bool")
        names = _validated_label_names(runner, kind="runner")
        if group_label not in names:
            continue
        registered_with_label += 1
        if status == "online":
            online_with_label += 1
            if busy:
                busy_with_label += 1
        elif status == "offline":
            offline_with_label += 1
    demand = 0
    for job in jobs:
        if not isinstance(job, dict):
            raise TypeError(f"queued job record must be a dict, got {type(job).__name__}")
        if group_label in _validated_label_names(job, kind="queued job"):
            demand += 1
    if online_with_label > 0:
        verdict = "provisioned"
    elif demand > 0:
        verdict = "starved"
    else:
        verdict = "awaiting_demand"
    return {
        "group_label": group_label,
        "online_runners_with_label": online_with_label,
        "registered_runners_with_label": registered_with_label,
        "offline_runners_with_label": offline_with_label,
        "busy_runners_with_label": busy_with_label,
        "queued_jobs_requiring_label": demand,
        "provisioning_verdict": verdict,
        "meets_issue_criterion": online_with_label > 0,
    }


def policy_provisioning_snapshot(
    runners: list[dict[str, Any]],
    queued_jobs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Cross-check public-heavy demand vs inventory via the single verdict implementation.

    Raises ``TypeError``/``ValueError`` on malformed inventory (see
    ``assess_public_heavy_provisioning``); callers surface that under their
    own ``errors`` field instead of failing the whole payload.
    """
    policy = load_public_heavy_policy()
    assessment = assess_public_heavy_provisioning(runners, queued_jobs)
    jobs = policy.get("jobs") if isinstance(policy.get("jobs"), list) else []
    return {
        "group_label": assessment["group_label"],
        "environment": policy.get("environment"),
        "workflow_jobs": jobs,
        "online_runners_with_label": assessment["online_runners_with_label"],
        "registered_runners_with_label": assessment["registered_runners_with_label"],
        "offline_runners_with_label": assessment["offline_runners_with_label"],
        "busy_runners_with_label": assessment["busy_runners_with_label"],
        "queued_jobs_requiring_label": assessment["queued_jobs_requiring_label"],
        "provisioning_verdict": assessment["provisioning_verdict"],
        "meets_issue_criterion": assessment["meets_issue_criterion"],
        "note": (
            "Jobs listed in config/public_repo_heavy_jobs.json require this label; "
            "zero online runners with the label yields unregistered, offline or busy stalls."
        ),
    }


def _runner_groups_for_classification(
    runner_groups: dict[str, Any] | None,
    findings: list[str],
) -> dict[str, Any]:
    """Use group access metadata only when selected repos are present (list API is often partial)."""
    payload = runner_groups or {}
    groups = payload.get("runner_groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list) or not groups:
        return {}
    incomplete: list[str] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        if group.get("visibility") == "selected" and not group.get("selected_repositories"):
            name = str(group.get("name") or "unknown")
            incomplete.append(name)
    if incomplete:
        findings.append(
            "org runner-groups payload omitted selected_repositories for "
            + ", ".join(sorted(incomplete))
            + "; runner_group_access classification skipped"
        )
        return {}
    return payload if isinstance(payload, dict) else {}


def _has_capacity_evidence(record: dict[str, Any]) -> bool:
    """True when a runner record carries a field classification can evidence.

    ``status``/``labels``/``busy`` are the fields the diagnostic consumes, so
    a record with none of them (or a non-string status) proves nothing about
    registered/online/busy capacity and must not drive a wait reason.
    """
    if isinstance(record.get("status"), str) and record.get("status"):
        return True
    if isinstance(record.get("labels"), (list, tuple)):
        return True
    return isinstance(record.get("busy"), bool)


def build_wait_reason_classification(
    *,
    sampled_jobs: list[dict[str, Any]],
    runners: list[dict[str, Any]],
    runner_groups: dict[str, Any] | None,
    api_findings: list[str] | None = None,
    runner_inventory_error: str | None = None,
    snapshot_complete: bool = True,
) -> dict[str, Any] | None:
    """Run shared ``analyze_snapshot`` on live samples (read-only).

    Returns ``None`` when there is nothing to classify or when the runner
    inventory snapshot is unavailable or carries no usable capacity
    evidence: a wait reason is only emitted with a complete capacity
    snapshot behind it (the caller records the error). An empty or
    evidence-free snapshot proves nothing, so classes such as
    ``offline``/``unregistered`` are never separated from it (#5272).
    """
    jobs = jobs_for_classification(sampled_jobs)
    runner_records = [runner for runner in runners if isinstance(runner, dict) and _has_capacity_evidence(runner)]
    if not jobs or runner_inventory_error or not runner_records:
        return None
    findings = list(api_findings or [])
    groups_payload = _runner_groups_for_classification(runner_groups, findings)
    diag = diagnostic_module()
    report = diag.analyze_snapshot(
        queued_jobs=jobs,
        runners=runner_records,
        runner_groups=groups_payload,
        api_findings=findings or None,
        snapshot_complete=snapshot_complete,
    )
    slim = {
        "classification_counts": report.get("classification_counts"),
        "classification_job_count": report.get("classification_job_count"),
        "top_causes": diag.top_causes(report.get("classification_counts") or {}),
        "runner_pool": report.get("runner_pool"),
        "runner_groups": report.get("runner_groups"),
        "f5_reserved_merge_group_label": report.get("f5_reserved_merge_group_label"),
        "api_findings": report.get("api_findings") or [],
        "snapshot_complete": snapshot_complete,
        "job_classifications": report.get("jobs") or [],
    }
    return slim
