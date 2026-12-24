"""CLI wiring tests for the #3995 public-heavy provisioning audit (offline slice).

The auditor library (backend/fleet/public_heavy_visibility_audit.py) ships the
verdict rules; these tests pin the production entry point operators use to run
it: scripts/public_heavy_provisioning_audit.py. Follows the subprocess-CLI
convention established by tests/test_workflow_runner_routing.py for #757.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from routers import queue, queue_diagnostics  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "public_heavy_provisioning_audit.py"
RUNNER_LABELS_DOC = REPO_ROOT / "docs" / "runner-labels.md"

POOL = "d-sorg-fleet-public-heavy"
ENVIRONMENT = "ci-self-hosted-heavy-public"
REPO = "D-sorganization/Runner_Dashboard"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )


def _write(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _group_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": POOL,
        "visibility": "selected",
        "allows_public_repositories": True,
        "environment": ENVIRONMENT,
        "selected_repositories": [REPO],
    }
    base.update(overrides)
    return base


def _diagnose_payload(
    *,
    online: Any = 2,
    heavy_jobs: int = 1,
    job_label: str = POOL,
    listed_repos: tuple[str, ...] = ("Runner_Dashboard", "Tools"),
    queued_runs: int = 1,
    jobs_total_count: int | None = None,
    listing_fails: bool = False,
    failing_repo: str | None = None,
    queue_cache: dict[str, Any] | None = None,
    at: datetime | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """A ``diagnose_queue()`` response at ``at``, after a JSON round trip.

    Only the GitHub calls, the cache and the clock are faked: the real
    ``_queue_impl()`` runs, including the failures it absorbs.
    """
    fleet_runner = {"id": 1, "name": "fleet", "status": "online", "busy": False, "labels": [{"name": "d-sorg-fleet"}]}
    heavy_runner = {**fleet_runner, "name": "heavy", "labels": [{"name": POOL}]}
    runners = [fleet_runner, *[{**heavy_runner, "id": 2 + n} for n in range(online)]]
    job = {"name": "Playwright e2e", "status": "queued", "labels": [job_label], "runner_group_name": None}
    clock = SimpleNamespace(now=lambda _tz: at or datetime.now(UTC))
    cache = queue_cache if queue_cache is not None else {}

    async def _gh(path: str) -> Any:
        if path.startswith("/orgs/") and "/repos?" in path:
            if listing_fails:
                raise RuntimeError("GitHub 502")
            return [{"name": name} for name in listed_repos]
        if "/jobs?" in path:
            jobs = [job] * heavy_jobs if "/runs/0/" in path else []
            return {"jobs": jobs, "total_count": len(jobs) if jobs_total_count is None else jobs_total_count}
        if "/actions/runs?" in path:
            if failing_repo is not None and f"/{failing_repo}/" in path:
                raise RuntimeError("GitHub 502")
            has_runs = "/Runner_Dashboard/" in path and "status=queued" in path
            return {"workflow_runs": [{"id": n, "status": "queued"} for n in range(queued_runs if has_runs else 0)]}
        return {"runner_groups": []}

    with (
        patch.object(queue, "_gh_api", _gh),
        patch.object(queue, "cache_get", lambda key, _ttl: cache.get(key)),
        patch.object(queue, "cache_set", cache.__setitem__),
        patch.object(queue, "datetime", clock),
        patch.object(queue_diagnostics, "datetime", clock),
        patch.object(queue_diagnostics, "cache_get", return_value=None),
        patch.object(queue_diagnostics, "cache_set"),
        patch.object(queue_diagnostics, "fetch_org_runners", AsyncMock(return_value={"runners": runners})),
        patch.object(queue_diagnostics, "gh_api_admin", _gh),
    ):
        response = asyncio.run(queue_diagnostics.diagnose_queue())
    return {**json.loads(json.dumps(response)), **overrides}


def _starved_before(**kwargs: Any) -> dict[str, Any]:
    """The pre-provisioning snapshot: 12 starved heavy jobs, recorded a minute ago."""
    kwargs.setdefault("at", datetime.now(UTC) - timedelta(minutes=1))
    return _diagnose_payload(online=0, heavy_jobs=12, **kwargs)


def _inputs(
    tmp_path: Path,
    *,
    group: dict[str, Any] | None = None,
    visibility: dict[str, Any] | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> list[str]:
    files = [
        ("group.json", group if group is not None else _group_payload()),
        ("visibility.json", visibility if visibility is not None else {REPO: False}),
        ("before.json", before if before is not None else _starved_before()),
        ("after.json", after if after is not None else _diagnose_payload()),
    ]
    flags: list[str] = []
    for name, payload in files:
        path = _write(tmp_path / name, payload)
        flag = {
            "group.json": "--runner-group",
            "visibility.json": "--repo-visibility",
            "before.json": "--diagnose-before",
            "after.json": "--diagnose-after",
        }[name]
        flags += [flag, str(path)]
    return flags


def test_unedited_diagnose_responses_pass_with_zero_exit(tmp_path: Path) -> None:
    result = _run(*_inputs(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "PASS" in result.stdout
    assert POOL in result.stdout


def test_json_format_emits_recomputed_report(tmp_path: Path) -> None:
    result = _run(*_inputs(tmp_path), "--format", "json")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["passed"] is True
    assert report["violations"] == []
    assert report["pool_name"] == POOL
    assert report["environment"] == ENVIRONMENT
    assert report["online_runners_with_label"] == 2
    assert report["label_mismatch_drop"] == 12


def test_default_manifest_is_the_repo_public_heavy_config(tmp_path: Path) -> None:
    """Without --manifest the CLI must read config/public_repo_heavy_jobs.json.

    A pool name that disagrees with that manifest must be flagged even though
    no manifest flag was passed.
    """
    result = _run(*_inputs(tmp_path, group=_group_payload(name="d-sorg-fleet-some-other")))
    assert result.returncode == 1
    assert "INVALID_POOL_NAME" in result.stdout


def test_starved_inventory_fails_closed(tmp_path: Path) -> None:
    after = _diagnose_payload(online=0, heavy_jobs=1)
    result = _run(*_inputs(tmp_path, after=after), "--format", "json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["passed"] is False
    assert report["violations"] == ["LABEL_MISMATCH_NOT_DROPPED", "NO_ONLINE_RUNNERS", "SERVING_POOL_MISMATCH"]
    assert report["online_runners_with_label"] == 0


def test_forged_verdict_fields_in_inputs_are_refused(tmp_path: Path) -> None:
    """The report is recomputed from raw fields; verdict-shaped inputs never pass through."""
    group = _group_payload(passed=True)
    after = _diagnose_payload(provisioning_verdict="provisioned")
    result = _run(
        *_inputs(tmp_path, group=group, after=after),
    )
    assert result.returncode == 2
    assert "UNEXPECTED_FIELDS" in result.stderr


def test_bool_in_int_field_is_refused(tmp_path: Path) -> None:
    after = _diagnose_payload()
    after["workflow_label_policy"]["online_runners_with_label"] = True
    result = _run(*_inputs(tmp_path, after=after))
    assert result.returncode == 2
    assert "online_runners_with_label" in result.stderr


def test_non_finite_json_constant_is_refused(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text('{"a": NaN}', encoding="utf-8")
    result = _run(*_inputs(tmp_path), "--repo-visibility", str(broken))
    assert result.returncode == 2
    assert "NON_FINITE_JSON" in result.stderr


def test_missing_input_file_is_reported(tmp_path: Path) -> None:
    flags = _inputs(tmp_path)
    flags[1] = str(tmp_path / "absent.json")
    result = _run(*flags)
    assert result.returncode == 2
    assert "MISSING_INPUT" in result.stderr


def test_snapshot_age_is_derived_from_generated_at(tmp_path: Path) -> None:
    """The CLI computes snapshot age from generated_at against --now."""
    before = _starved_before(at=datetime(2026, 12, 23, 18, 0, tzinfo=UTC))
    after = _diagnose_payload(at=datetime(2026, 12, 23, 18, 4, 30, tzinfo=UTC))
    result = _run(
        *_inputs(tmp_path, before=before, after=after),
        "--now",
        "2026-12-23T18:05:00+00:00",
        "--format",
        "json",
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["passed"] is True


def test_generated_at_older_than_budget_flags_stale(tmp_path: Path) -> None:
    before = _starved_before(at=datetime(2026, 12, 23, 16, 59, tzinfo=UTC))
    after = _diagnose_payload(at=datetime(2026, 12, 23, 17, 0, tzinfo=UTC))
    result = _run(
        *_inputs(tmp_path, before=before, after=after),
        "--now",
        "2026-12-23T18:05:00+00:00",
        "--format",
        "json",
    )
    assert result.returncode == 1
    assert "STALE_DIAGNOSE_SNAPSHOT" in json.loads(result.stdout)["violations"]


def test_generated_at_in_the_future_is_refused(tmp_path: Path) -> None:
    after = _diagnose_payload()
    after["generated_at"] = "2026-12-23T19:00:00+00:00"
    before = _starved_before(at=datetime(2026, 12, 23, 18, 4, tzinfo=UTC))
    result = _run(*_inputs(tmp_path, before=before, after=after), "--now", "2026-12-23T18:05:00+00:00")
    assert result.returncode == 2
    assert "INVALID_TIMESTAMP" in result.stderr


def _assert_refused(result: subprocess.CompletedProcess[str], code: str) -> None:
    assert result.returncode == 2, result.stdout
    assert "PASS" not in result.stdout
    assert code in result.stderr


@pytest.mark.parametrize("snapshot", ["before", "after"])
def test_queue_source_down_is_refused(tmp_path: Path, snapshot: str) -> None:
    """An unreachable queue reads as empty; that is not an observed mismatch count (#3995)."""
    at = datetime.now(UTC) - timedelta(minutes=1) if snapshot == "before" else None
    down = _diagnose_payload(listing_fails=True, at=at)
    assert down["jobs_sampled"] == 0
    result = _run(*_inputs(tmp_path, **{snapshot: down}))
    _assert_refused(result, "INCOMPLETE_SNAPSHOT")
    assert "unavailable" in result.stderr


def test_stale_queue_cache_is_refused(tmp_path: Path) -> None:
    """The fallback cache may be up to a year old while ``generated_at`` is current."""
    cache: dict[str, Any] = {}
    _diagnose_payload(queue_cache=cache, at=datetime.now(UTC) - timedelta(hours=1))
    del cache["queue"]
    after = _diagnose_payload(queue_cache=cache, listing_fails=True)
    result = _run(*_inputs(tmp_path, after=after))
    _assert_refused(result, "INCOMPLETE_SNAPSHOT")
    assert "stale" in result.stderr


def test_partial_repository_listing_is_refused(tmp_path: Path) -> None:
    result = _run(*_inputs(tmp_path, after=_diagnose_payload(failing_repo="Tools")))
    _assert_refused(result, "INCOMPLETE_SNAPSHOT")
    assert "partial" in result.stderr


def test_partial_queue_served_from_cache_is_refused(tmp_path: Path) -> None:
    """``_queue_impl()`` relabels a cached partial result as ``cache``; it is still partial."""
    cache: dict[str, Any] = {}
    _diagnose_payload(queue_cache=cache, failing_repo="Tools")
    result = _run(*_inputs(tmp_path, after=_diagnose_payload(queue_cache=cache)))
    _assert_refused(result, "INCOMPLETE_SNAPSHOT")


def test_complete_queue_served_from_cache_still_passes(tmp_path: Path) -> None:
    cache: dict[str, Any] = {}
    _diagnose_payload(queue_cache=cache)
    result = _run(*_inputs(tmp_path, after=_diagnose_payload(queue_cache=cache)))
    assert result.returncode == 0, result.stderr


def test_same_snapshot_as_before_and_after_is_refused(tmp_path: Path) -> None:
    snapshot = _diagnose_payload(heavy_jobs=1)
    _assert_refused(_run(*_inputs(tmp_path, before=snapshot, after=snapshot)), "SNAPSHOT_ORDER")


def test_after_snapshot_recorded_first_is_refused(tmp_path: Path) -> None:
    after = _diagnose_payload(at=datetime.now(UTC) - timedelta(minutes=2))
    _assert_refused(_run(*_inputs(tmp_path, after=after)), "SNAPSHOT_ORDER")


@pytest.mark.parametrize(
    "sample",
    [{"queued_runs": 45}, {"online": 1, "heavy_jobs": 60}, {"jobs_total_count": 130}],
    ids=["runs", "jobs", "job-page"],
)
def test_truncated_sample_is_refused(tmp_path: Path, sample: dict[str, int]) -> None:
    """Jobs outside the sample were never checked, so the mismatch count is only a lower bound."""
    result = _run(*_inputs(tmp_path, after=_diagnose_payload(**sample)))
    _assert_refused(result, "INCOMPLETE_SNAPSHOT")
    assert "sampled" in result.stderr


def test_before_without_a_heavy_job_is_refused(tmp_path: Path) -> None:
    """With no heavy job observed there is no mismatch whose drop could be shown."""
    before = _diagnose_payload(online=0, heavy_jobs=0, at=datetime.now(UTC) - timedelta(minutes=1))
    _assert_refused(_run(*_inputs(tmp_path, before=before)), "NO_HEAVY_JOBS_OBSERVED")


@pytest.mark.parametrize(
    "observed",
    [{"queued_runs": 0}, {"job_label": "d-sorg-fleet"}, {"listed_repos": ("Tools",)}],
    ids=["empty-queue", "only-other-jobs", "heavy-repo-not-listed"],
)
def test_after_without_a_heavy_job_is_refused(tmp_path: Path, observed: dict[str, Any]) -> None:
    """A backlog that timed out, was cancelled or was never queried is not a backlog that was served."""
    after = _diagnose_payload(**observed)
    assert after["queue_snapshot"]["complete"] is True
    result = _run(*_inputs(tmp_path, after=after))
    _assert_refused(result, "NO_HEAVY_JOBS_OBSERVED")
    assert "diagnose-after" in result.stderr


def test_runner_labels_doc_documents_the_cli() -> None:
    text = RUNNER_LABELS_DOC.read_text(encoding="utf-8")
    assert "public_heavy_provisioning_audit.py" in text
