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
