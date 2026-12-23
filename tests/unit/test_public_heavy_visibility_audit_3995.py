"""Failing-first (RED) offline unit tests for Runner_Dashboard#3995 visibility & readiness audit."""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
from typing import Any

import pytest

from backend.fleet.public_heavy_visibility_audit import (
    DiagnoseSnapshot,
    PoolReadinessAuditReport,
    PublicHeavyAuditError,
    RunnerGroupPolicySnapshot,
    audit_public_heavy_readiness,
    load_public_heavy_manifest,
)

MODULE_PATH = Path("backend/fleet/public_heavy_visibility_audit.py")
EXPECTED_ENV = "ci-self-hosted-heavy-public"


def _manifest() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "pool_name": "d-sorg-fleet-public-heavy",
        "required_labels": ["self-hosted", "linux", "x64", "public-heavy"],
        "allowed_repositories": ["D-sorganization/UpstreamDrift", "D-sorganization/Tools"],
        "environment_policy": {"allowed_environments": [EXPECTED_ENV]},
    }


def _group(**overrides: Any) -> RunnerGroupPolicySnapshot:
    base: dict[str, Any] = {
        "name": "d-sorg-fleet-public-heavy",
        "visibility": "selected",
        "allows_public_repositories": True,
        "environment": EXPECTED_ENV,
        "selected_repositories": ("D-sorganization/UpstreamDrift",),
    }
    base.update(overrides)
    return RunnerGroupPolicySnapshot(**base)


def _snap(
    *,
    online: int = 2,
    mismatch: int = 0,
    matched_pool: str | None = "d-sorg-fleet-public-heavy",
    serving_pools: tuple[str, ...] = ("d-sorg-fleet-public-heavy",),
    age_sec: float = 5.0,
) -> DiagnoseSnapshot:
    return DiagnoseSnapshot(
        online_runners_with_label=online,
        label_mismatch_count=mismatch,
        matched_pool=matched_pool,
        serving_pools=serving_pools,
        snapshot_age_sec=age_sec,
    )


def test_ac01_nominal_cross_check_passes_and_is_deterministic() -> None:
    raw = _manifest()
    raw_copy = copy.deepcopy(raw)
    report = audit_public_heavy_readiness(
        manifest=raw,
        runner_group=_group(),
        repo_visibility_map={"D-sorganization/UpstreamDrift": False},
        diagnose_before=_snap(online=0, mismatch=4, matched_pool=None, serving_pools=()),
        diagnose_after=_snap(online=2, mismatch=0),
        max_snapshot_age_sec=60.0,
    )
    assert report.passed is True
    assert report.violations == ()
    assert report.label_mismatch_drop == 4
    assert report.online_runners_with_label == 2
    assert json.loads(report.to_json())["passed"] is True
    assert raw == raw_copy


@pytest.mark.parametrize(
    ("group_kwargs", "vis_map", "expected_code"),
    [
        ({"visibility": "all"}, {"D-sorganization/UpstreamDrift": False}, "INVALID_VISIBILITY"),
        ({"allows_public_repositories": False}, {"D-sorganization/UpstreamDrift": False}, "PUBLIC_REPOS_DISABLED"),
        ({"environment": "public-heavy-ci"}, {"D-sorganization/UpstreamDrift": False}, "INVALID_ENVIRONMENT"),
        (
            {"selected_repositories": ("D-sorganization/UnknownRepo",)},
            {"D-sorganization/UnknownRepo": False},
            "UNALLOWLISTED_REPOSITORY",
        ),
        (
            {"selected_repositories": ("D-sorganization/UpstreamDrift",)},
            {"D-sorganization/UpstreamDrift": True},
            "PRIVATE_OR_UNKNOWN_REPOSITORY",
        ),
    ],
)
def test_ac02_runner_group_policy_and_visibility_violations(
    group_kwargs: dict[str, Any], vis_map: dict[str, bool], expected_code: str
) -> None:
    report = audit_public_heavy_readiness(
        manifest=_manifest(),
        runner_group=_group(**group_kwargs),
        repo_visibility_map=vis_map,
        diagnose_before=_snap(online=0, mismatch=3, matched_pool=None, serving_pools=()),
        diagnose_after=_snap(online=1, mismatch=0),
    )
    assert report.passed is False
    assert expected_code in report.violations


def test_ac03_rejects_zero_online_no_drop_and_d_sorg_fleet_relabel_workaround() -> None:
    report = audit_public_heavy_readiness(
        manifest=_manifest(),
        runner_group=_group(),
        repo_visibility_map={"D-sorganization/UpstreamDrift": False},
        diagnose_before=_snap(online=0, mismatch=3, matched_pool=None, serving_pools=()),
        diagnose_after=_snap(
            online=0,
            mismatch=3,
            matched_pool="d-sorg-fleet",
            serving_pools=("d-sorg-fleet",),
            age_sec=120.0,
        ),
        max_snapshot_age_sec=60.0,
    )
    assert report.passed is False
    assert set(report.violations) >= {
        "NO_ONLINE_RUNNERS",
        "LABEL_MISMATCH_NOT_DROPPED",
        "FORBIDDEN_RELABEL_WORKAROUND",
        "STALE_DIAGNOSE_SNAPSHOT",
    }


@pytest.mark.parametrize("bad_int", [True, False, -1, 1.5, float("nan"), float("inf"), float("-inf"), "2", None])
def test_ac04_rejects_invalid_numeric_counts(bad_int: Any) -> None:
    with pytest.raises(PublicHeavyAuditError, match="INVALID_INT_FIELD"):
        DiagnoseSnapshot(
            online_runners_with_label=bad_int,
            label_mismatch_count=0,
            matched_pool="d-sorg-fleet-public-heavy",
            serving_pools=("d-sorg-fleet-public-heavy",),
            snapshot_age_sec=1.0,
        )


@pytest.mark.parametrize("bad_float", [True, False, -0.01, float("nan"), float("inf"), float("-inf"), "5.0", None])
def test_ac04_rejects_invalid_float_bounds(bad_float: Any) -> None:
    with pytest.raises(PublicHeavyAuditError, match="INVALID_FLOAT_FIELD"):
        DiagnoseSnapshot(
            online_runners_with_label=1,
            label_mismatch_count=0,
            matched_pool="d-sorg-fleet-public-heavy",
            serving_pools=("d-sorg-fleet-public-heavy",),
            snapshot_age_sec=bad_float,
        )


def test_ac05_manifest_loader_rejects_missing_and_non_finite_json(tmp_path: Path) -> None:
    with pytest.raises(PublicHeavyAuditError, match="MISSING_MANIFEST"):
        load_public_heavy_manifest(tmp_path / "missing.json")

    bad_json = tmp_path / "bad.json"
    bad_json.write_text('{"schema_version": NaN}', encoding="utf-8")
    with pytest.raises(PublicHeavyAuditError, match="NON_FINITE_JSON"):
        load_public_heavy_manifest(bad_json)


@pytest.mark.parametrize(
    ("passed", "violations"),
    [
        (True, ("NO_ONLINE_RUNNERS",)),
        (False, ()),
        (False, ("STALE_DIAGNOSE_SNAPSHOT", "NO_ONLINE_RUNNERS")),
        (True, ("NO_ONLINE_RUNNERS", "NO_ONLINE_RUNNERS")),
    ],
)
def test_forged_report_records_are_refused(passed: bool, violations: tuple[str, ...]) -> None:
    with pytest.raises(PublicHeavyAuditError, match="INVALID_REPORT"):
        PoolReadinessAuditReport(
            passed=passed,
            pool_name="d-sorg-fleet-public-heavy",
            environment=EXPECTED_ENV,
            online_runners_with_label=2,
            label_mismatch_drop=4,
            violations=violations,
        )


def test_ac06_ast_hygiene_zero_assert_print_and_network_imports() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    forbidden_imports = {"socket", "urllib", "http", "requests", "subprocess"}
    for node in ast.walk(tree):
        assert not isinstance(node, ast.Assert), "Bare assert forbidden under python -O"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "print", "print() forbidden"
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] not in forbidden_imports for alias in node.names)
        if isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden_imports


REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_MANIFEST_PATH = REPO_ROOT / "config" / "public_repo_heavy_jobs.json"


def _real_manifest() -> dict[str, Any]:
    payload = json.loads(REAL_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _audit_with_manifest(manifest: dict[str, Any], *, pool: str, env: str) -> Any:
    return audit_public_heavy_readiness(
        manifest=manifest,
        runner_group=RunnerGroupPolicySnapshot(
            name=pool,
            visibility="selected",
            allows_public_repositories=True,
            environment=env,
            selected_repositories=("D-sorganization/Runner_Dashboard",),
        ),
        repo_visibility_map={"D-sorganization/Runner_Dashboard": False},
        diagnose_before=_snap(online=0, mismatch=2, matched_pool=None, serving_pools=()),
        diagnose_after=_snap(online=2, mismatch=0, matched_pool=pool, serving_pools=(pool,)),
        max_snapshot_age_sec=60.0,
    )


def test_real_public_heavy_manifest_nominal_passes() -> None:
    """PR 5265 finding 1: the auditor must read config/public_repo_heavy_jobs.json."""
    manifest = _real_manifest()
    # Keys the real file actually carries (no schema_version/pool_name/...).
    report = audit_public_heavy_readiness(
        manifest=load_public_heavy_manifest(REAL_MANIFEST_PATH),
        runner_group=RunnerGroupPolicySnapshot(
            name=str(manifest["group_label"]),
            visibility="selected",
            allows_public_repositories=True,
            environment=str(manifest["environment"]),
            selected_repositories=("D-sorganization/Runner_Dashboard",),
        ),
        repo_visibility_map={"D-sorganization/Runner_Dashboard": False},
        diagnose_before=_snap(online=0, mismatch=2, matched_pool=None, serving_pools=()),
        diagnose_after=_snap(online=2, mismatch=0),
        max_snapshot_age_sec=60.0,
    )
    assert report.passed is True, report.violations
    assert report.violations == ()


def test_pool_and_environment_derived_from_manifest_not_constants() -> None:
    """PR 5265 finding 2: renaming in the manifest must move the auditor."""
    manifest = _real_manifest()
    renamed = copy.deepcopy(manifest)
    renamed["group_label"] = "renamed-pool"
    renamed["environment"] = "renamed-env"
    report = _audit_with_manifest(renamed, pool="renamed-pool", env="renamed-env")
    assert report.passed is True, report.violations
    stale = _audit_with_manifest(renamed, pool=str(manifest["group_label"]), env=str(manifest["environment"]))
    assert "INVALID_POOL_NAME" in stale.violations
    assert "INVALID_ENVIRONMENT" in stale.violations


def test_module_does_not_hardcode_pool_or_environment_strings() -> None:
    manifest = _real_manifest()
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert str(manifest["group_label"]) not in source
    assert str(manifest["environment"]) not in source


def test_snapshot_age_sec_is_required() -> None:
    """PR 5265 finding 3: omitting snapshot_age_sec must not default to passing."""
    with pytest.raises(TypeError):
        DiagnoseSnapshot(  # type: ignore[call-arg]
            online_runners_with_label=1,
            label_mismatch_count=0,
            matched_pool=None,
            serving_pools=(),
        )


def _audit_real(*, repos: tuple[str, ...] = ("D-sorganization/Runner_Dashboard",), **after: Any) -> Any:
    manifest = _real_manifest()
    return audit_public_heavy_readiness(
        manifest=manifest,
        runner_group=_group(
            environment=str(manifest["environment"]),
            selected_repositories=repos,
        ),
        repo_visibility_map={name: False for name in repos},
        diagnose_before=_snap(online=0, mismatch=2, matched_pool=None, serving_pools=()),
        diagnose_after=_snap(**after),
    )


@pytest.mark.parametrize(
    ("matched_pool", "serving_pools"),
    [
        ("ubuntu-latest", ("some-other-pool",)),
        (None, ()),
        ("ubuntu-latest", ("d-sorg-fleet-public-heavy",)),
    ],
)
def test_after_evidence_must_name_the_manifest_pool(matched_pool: str | None, serving_pools: tuple[str, ...]) -> None:
    report = _audit_real(matched_pool=matched_pool, serving_pools=serving_pools)
    assert report.violations == ("SERVING_POOL_MISMATCH",)


def test_empty_selected_repositories_is_a_violation() -> None:
    assert _audit_real(repos=()).violations == ("NO_SELECTED_REPOSITORIES",)


def test_real_manifest_enforces_the_repository_allow_list() -> None:
    assert _audit_real(repos=("evil/anything",)).violations == ("UNALLOWLISTED_REPOSITORY",)


def test_repository_shape_without_allow_list_fails_closed() -> None:
    manifest = _real_manifest()
    del manifest["allowed_repositories"]
    with pytest.raises(PublicHeavyAuditError, match="INVALID_MANIFEST"):
        _audit_with_manifest(manifest, pool=str(manifest["group_label"]), env=str(manifest["environment"]))
