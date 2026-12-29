"""Module-level checks for ``backend/ci_fix_shadow_buckets.py`` (#5304).

Dispatch-path behaviour is covered in ``tests/api/test_ci_fix_shadow_buckets_5304.py``.
"""

from __future__ import annotations

import os
from pathlib import Path

import ci_fix_dispatch
import ci_fix_shadow_buckets as shadow
import pytest


def test_unmatched_log_is_unclassified_and_keyed_by_workflow() -> None:
    first = shadow.bucket_ci_failure("CI Standard", "nothing recognisable")
    other = shadow.bucket_ci_failure("Frontend Tests", "nothing recognisable")

    assert first.bucket == shadow.UNCLASSIFIED
    assert first.fingerprint != other.fingerprint


def test_db_path_honours_the_environment_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(tmp_path / "samples.db"))

    assert shadow.shadow_db_path() == tmp_path / "samples.db"


def test_empty_store_summary_zero_fills_every_bucket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(tmp_path / "samples.db"))

    summary = shadow.shadow_summary()

    assert summary["samples"] == 0
    assert summary["classified"] == 0
    assert summary["by_bucket"] == dict.fromkeys(shadow.BUCKETS, 0)


def test_dispatch_stores_remain_isolated_between_tests(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Late workers must still resolve a disposable store after per-test patches unwind (#5408)."""
    session_root = Path(os.environ["RUNNER_DASHBOARD_CONFIG_DIR"])
    monkeypatch.undo()
    for path in (ci_fix_dispatch.DEFAULT_AUDIT_PATH, shadow.shadow_db_path()):
        assert path.is_relative_to(session_root)
        assert not path.is_relative_to(tmp_path)


@pytest.mark.parametrize(
    "template",
    [
        "Would reformat: backend/v{version}/models.py",
        "would reformat tests/test_api_530{version}.py",
        "backend/v{version}/models.py:{line}:{column}: F401 unused import",
        "backend/v{version}/models.py:{line}: error: Missing return  [return]",
        "src/v{version}/model.ts({line},{column}): error TS2322: Type mismatch",
    ],
)
def test_numbered_sources_are_distinct_despite_location_noise(template: str) -> None:
    first = shadow.bucket_ci_failure("CI", template.format(version=1, line=18, column=2))
    moved = template.format(version=1, line=29, column=4)
    assert first == shadow.bucket_ci_failure("Nightly", f"2026-12-26T12:34:56Z {moved}")
    assert first != shadow.bucket_ci_failure("CI", template.format(version=2, line=18, column=2))
    assert first != shadow.bucket_ci_failure("CI", template.format(version="01", line=18, column=2))


@pytest.mark.parametrize(
    ("diagnostic", "bucket"),
    [
        ("Would reformat: backend/v1/models.py", "lint_format"),
        ("would reformat backend/v1/models.py", "lint_format"),
        ("backend/v1/models.py:18:2: F401 unused import", "lint_format"),
        ("backend/v1/models.py:18: error: Missing return  [return]", "type_check"),
        ("src/v1/model.ts(18,2): error TS2322: Type mismatch", "type_check"),
        ("src/v1/model.ts:18:2: error TS2322: Type mismatch", "type_check"),
    ],
)
def test_buildkit_progress_does_not_hide_or_change_source_paths(diagnostic: str, bucket: str) -> None:
    first = shadow.bucket_ci_failure("CI", f"2026-12-26T12:34:56Z #14 12.31 {diagnostic}")
    assert first.bucket == bucket
    assert first == shadow.bucket_ci_failure("CI", f"#8 0.502 {diagnostic}")
    assert first == shadow.bucket_ci_failure("CI", diagnostic)
    assert first != shadow.bucket_ci_failure("CI", "#14 12.31 " + diagnostic.replace("v1", "v2"))


@pytest.mark.parametrize("root", ["/tmp", "C:/temp"])
def test_absolute_build_directories_still_ignore_run_ids(root: str) -> None:
    first = shadow.bucket_ci_failure("CI", f"Would reformat: {root}/run-123/models.py")
    assert first == shadow.bucket_ci_failure("CI", f"Would reformat: {root}/run-987/models.py")


def test_shadow_store_deduplicates_per_source_in_one_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(tmp_path / "shadow.db"))
    for version, line in [(1, 18), (1, 29), (2, 18)]:
        shadow.record_shadow_sample(
            repo="Demo",
            pr_number=7,
            head_sha="a" * 40,
            run_id=11,
            workflow_name="CI",
            live_failure_type="lint",
            log_text=f"backend/v{version}/models.py:{line}:2: F401 unused import",
        )
    assert shadow.shadow_summary()["by_bucket_and_live_type"] == {"lint_format": {"lint": 2}}


@pytest.mark.parametrize(
    "summary",
    [
        "FAILED tests/test_math.py::test_add[1 - 2] - AssertionError",
        "ERROR tests/test_db.py::test_query[pool 12] - fixture unavailable",
        "ERROR tests/test_import.py - ImportError",
    ],
)
def test_buildkit_pytest_summary_matches_plain_output(summary: str) -> None:
    plain = shadow.bucket_ci_failure("CI", summary)
    assert plain.bucket == "test_failure"
    progress = f"2026-12-27T12:34:56Z #11 16.2 {summary}"
    assert shadow.bucket_ci_failure("Build", progress) == plain
    other = "FAILED tests/test_other.py::test_example"
    assert shadow.bucket_ci_failure("Build", f"{other}\n{progress}") == shadow.bucket_ci_failure(
        "CI", f"{summary}\n{other}"
    )


@pytest.mark.parametrize("line", ["ERROR cache", "FAILED build", "ERROR: process exited with code 1"])
def test_buildkit_progress_does_not_turn_build_errors_into_tests(line: str) -> None:
    assert shadow.bucket_ci_failure("Build", f"#7 0.12 {line}").bucket == shadow.UNCLASSIFIED


def test_buildkit_shadow_samples_deduplicate_only_repeated_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(tmp_path / "shadow.db"))
    for prefix, case in [("#11 16.2 ", 1), ("#42 3 ", 2), ("", 1), ("#18 0.12 ", 2)]:
        shadow.record_shadow_sample(
            repo="Demo",
            pr_number=7,
            head_sha="a" * 40,
            run_id=11,
            workflow_name="Build",
            live_failure_type="test",
            log_text=f"{prefix}FAILED tests/test_math.py::test_add[case {case}] - assertion failed",
        )
    assert shadow.shadow_summary()["by_bucket_and_live_type"] == {"test_failure": {"test": 2}}
