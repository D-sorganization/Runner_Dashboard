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
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from routers import queue_diagnostics  # noqa: E402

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


def _diagnose_payload(*, online: Any = 2, starved_jobs: int = 0, **overrides: Any) -> dict[str, Any]:
    """A real ``diagnose_queue()`` response for a pool with that inventory, after a JSON round trip."""
    fleet_runner = {"id": 1, "name": "fleet", "status": "online", "busy": False, "labels": [{"name": "d-sorg-fleet"}]}
    heavy_runner = {**fleet_runner, "name": "heavy", "labels": [{"name": POOL}]}
    runners = [fleet_runner, *[{**heavy_runner, "id": 2 + n} for n in range(online)]]
    run = {"id": 7, "name": "Frontend Tests", "status": "queued", "repository": {"name": "Runner_Dashboard"}}
    job = {"name": "Playwright e2e", "status": "queued", "labels": [POOL], "runner_group_name": None}

    async def _gh(path: str) -> dict[str, Any]:
        return {"jobs": [job] * starved_jobs} if path.startswith("/repos/") else {"runner_groups": []}

    with (
        patch.object(queue_diagnostics, "cache_get", return_value=None),
        patch.object(queue_diagnostics, "cache_set"),
        patch.object(queue_diagnostics, "_queue_impl", AsyncMock(return_value={"queued": [run], "in_progress": []})),
        patch.object(queue_diagnostics, "fetch_org_runners", AsyncMock(return_value={"runners": runners})),
        patch.object(queue_diagnostics, "gh_api_admin", _gh),
    ):
        response = asyncio.run(queue_diagnostics.diagnose_queue())
    return {**json.loads(json.dumps(response)), **overrides}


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
        ("before.json", before if before is not None else _diagnose_payload(online=0, starved_jobs=12)),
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
    after = _diagnose_payload(online=0, starved_jobs=1)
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
    before = _diagnose_payload(online=0, starved_jobs=12)
    before["generated_at"] = "2026-12-23T18:00:00+00:00"
    after = _diagnose_payload()
    after["generated_at"] = "2026-12-23T18:04:30+00:00"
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
    after = _diagnose_payload()
    after["generated_at"] = "2026-12-23T17:00:00+00:00"
    before = _diagnose_payload(online=0, starved_jobs=12, generated_at="2026-12-23T18:04:00+00:00")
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
    before = _diagnose_payload(generated_at="2026-12-23T18:04:00+00:00")
    result = _run(*_inputs(tmp_path, before=before, after=after), "--now", "2026-12-23T18:05:00+00:00")
    assert result.returncode == 2
    assert "INVALID_TIMESTAMP" in result.stderr


def test_runner_labels_doc_documents_the_cli() -> None:
    text = RUNNER_LABELS_DOC.read_text(encoding="utf-8")
    assert "public_heavy_provisioning_audit.py" in text
