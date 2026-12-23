"""Deterministic CI failure bucketing in shadow mode (#5304, panel th_c99b2384fa10 PR 1).

Shadow contract: bucketing is computed and recorded alongside the legacy
``classify_failure_type`` result, but never changes eligibility, routing, or the
legacy failure type. The same failure input always yields the same bucket and
signature, and volatile log details (durations, line numbers, SHAs, timestamps)
never change the signature.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import ci_fix_service
import pytest
from ci_failure_bucketing import bucket_ci_failure, resolve_bucketing_mode
from ci_fix_dispatch import CIFixLockManager
from identity import Principal

OPERATOR = Principal(id="op", type="human", name="Op", roles=["operator"], scopes=["remediation.dispatch"])


# ─── deterministic bucketing ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("workflow_name", "log_excerpt", "expected"),
    [
        ("CI", "error: timed out after 600s waiting for lock", "timeout"),
        ("CI", "runner lost communication with the server", "runner"),
        ("CI", "No space left on device", "runner"),
        ("CI", "rustc: command not found", "runner"),
        ("CI", "CONFLICT (content): Merge conflict in backend/x.py", "conflict"),
        ("CodeQL", "codeql detected a security vulnerability", "security"),
        ("ruff lint check", "F401 unused import", "lint"),
        ("CI", "src/x.py:12: error: Incompatible types in assignment [misc]", "type"),
        ("CI", "npm ERR! code ELIFECYCLE \nerror Command failed with exit code 1.", "build"),
        ("ci-spec-check", "SPEC.md change row missing", "spec"),
        ("CI", "FAILED tests/test_x.py::test_y - AssertionError", "test"),
        ("CI", "", "unknown"),
    ],
)
def test_bucket_is_deterministic(workflow_name: str, log_excerpt: str, expected: str) -> None:
    first = bucket_ci_failure(workflow_name=workflow_name, log_excerpt=log_excerpt, failing_tests=[])
    second = bucket_ci_failure(workflow_name=workflow_name, log_excerpt=log_excerpt, failing_tests=[])
    assert first.bucket == expected
    assert first == second
    assert first.mode == "shadow"
    assert first.signature


@pytest.mark.parametrize(
    ("log_excerpt", "failing_tests", "expected"),
    [
        ("FAILED tests/test_timeout.py::test_timeout_default - AssertionError", ["t::a"], "test"),
        ("pytest --timeout=60\nAssertionError: a", ["t::a"], "test"),
        ("Failed: Timeout >60.0s", ["t::a"], "timeout"),
        ("FAILED tests/test_merge.py::test_resolves_conflict", ["t::a"], "test"),
        ("FileNotFoundError: No such file or directory: 'x.json'", [], "test"),
        ("runner lost communication\nNo such file or directory", ["t::a"], "runner"),
        ("Run pytest\nAssertionError: a", [], "test"),
        # Verbatim pytest-timeout 2.4.0 summary line.
        ("FAILED test_slow.py::test_slow - Failed: Timeout (>1.0s) from pytest-timeout.", ["t::a"], "timeout"),
        ("The operation was canceled due to timeout", [], "timeout"),
    ],
)
def test_review_misclassifications(log_excerpt: str, failing_tests: list[str], expected: str) -> None:
    result = bucket_ci_failure(workflow_name="CI", log_excerpt=log_excerpt, failing_tests=failing_tests)
    assert result is not None
    assert result.bucket == expected


def test_signature_uses_first_error_line_not_first_line() -> None:
    a = bucket_ci_failure(workflow_name="CI", log_excerpt="Run pytest\nAssertionError: a", failing_tests=[])
    b = bucket_ci_failure(workflow_name="CI", log_excerpt="Run pytest\nKeyError: b", failing_tests=[])
    assert a is not None and b is not None
    assert a.signature != b.signature


def test_log_cue_beats_workflow_name() -> None:
    result = bucket_ci_failure(
        workflow_name="ruff lint check",
        log_excerpt="Merge conflict in backend/x.py",
        failing_tests=[],
    )
    assert result.bucket == "conflict"


def test_cancelled_conclusion_buckets_as_cancelled() -> None:
    result = bucket_ci_failure(workflow_name="CI", log_excerpt="", failing_tests=[], conclusion="cancelled")
    assert result.bucket == "cancelled"


def test_volatile_log_details_do_not_change_signature() -> None:
    a = bucket_ci_failure(
        workflow_name="CI",
        log_excerpt="FAILED tests/test_x.py::test_y - assert 1 == 2 after 3.42s at line 12 (abc1234deadbeef)",
        failing_tests=["tests/test_x.py::test_y"],
    )
    b = bucket_ci_failure(
        workflow_name="CI",
        log_excerpt="FAILED tests/test_x.py::test_y - assert 10 == 20 after 9.99s at line 987 (0000fffdeadbeef)",
        failing_tests=["tests/test_x.py::test_y"],
    )
    assert a.bucket == b.bucket == "test"
    assert a.signature == b.signature


def test_legacy_failure_type_is_reported_for_shadow_comparison() -> None:
    result = bucket_ci_failure(workflow_name="ruff lint check", log_excerpt="", failing_tests=[])
    assert result.bucket == "lint"
    assert result.legacy_failure_type == "lint"
    assert result.agrees_with_legacy is True


def test_none_inputs_are_coerced_not_raised() -> None:
    result = bucket_ci_failure(workflow_name=None, log_excerpt=None, failing_tests=None)  # type: ignore[arg-type]
    assert result.bucket == "unknown"


# ─── mode resolution (shadow only in PR 1) ───────────────────────────────────


def test_default_mode_is_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CI_FAILURE_BUCKETING_MODE", raising=False)
    assert resolve_bucketing_mode() == "shadow"


def test_off_mode_disables_bucketing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_FAILURE_BUCKETING_MODE", "off")
    assert resolve_bucketing_mode() == "off"
    assert bucket_ci_failure(workflow_name="CI", log_excerpt="FAILED tests/test_x.py::t", failing_tests=[]) is None


def test_unknown_mode_value_fails_safe_to_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_FAILURE_BUCKETING_MODE", "canary")
    assert resolve_bucketing_mode() == "shadow"


# ─── shadow wiring: recorded on the audit row, routing unchanged ─────────────


class _FakeLauncher:
    def __init__(self) -> None:
        self.commands: list[Any] = []

    async def __call__(self, cmd: Any, caller: Principal) -> dict[str, Any]:
        self.commands.append(cmd)
        return {"dry_run": False, "run": {"id": "run-bucket", "status": "queued"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["feat/test", "cursor/test"])
async def test_dispatch_records_shadow_bucket_without_changing_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    from scripts import cursor_cloud_handoff

    monkeypatch.setattr(cursor_cloud_handoff, "emit_handoff_checkin", lambda *a, **k: {})
    monkeypatch.setattr(ci_fix_service, "GLOBAL_CI_FIX_LOCK_MGR", CIFixLockManager(path=tmp_path / "locks.db"))
    from ci_fix_attempt_store import CIFixAttemptStore

    attempt_store = CIFixAttemptStore(tmp_path / "locks.db")
    monkeypatch.setattr(ci_fix_service, "global_ci_fix_attempt_store", lambda: attempt_store)
    monkeypatch.setattr(
        ci_fix_service, "available_providers", lambda: dict.fromkeys(("claude", "codex", "antigravity"), True)
    )
    audit_path = tmp_path / "audit.json"
    import ci_fix_dispatch

    monkeypatch.setattr(ci_fix_dispatch, "DEFAULT_AUDIT_PATH", audit_path)
    monkeypatch.delenv("CI_FAILURE_BUCKETING_MODE", raising=False)

    launcher = _FakeLauncher()
    req = ci_fix_service.CIFixDispatchRequest(
        repo="Runner_Dashboard",
        pr_number=5304,
        branch=branch,
        workflow_name="CI",
        log_tail="2026-01-01T00:00:00Z FAILED tests/test_x.py::test_y - AssertionError after 1.23s",
    )
    result = await ci_fix_service.dispatch_ci_fix(req, OPERATOR, launcher=launcher)

    assert result["staff_run_id"] == ("" if branch.startswith("cursor/") else "run-bucket")
    rows = json.loads(audit_path.read_text(encoding="utf-8"))
    assert len(rows) == 1
    row = rows[0]
    # Legacy routing inputs are untouched by the shadow bucket.
    assert row["failure_type"] == "test"
    assert row["bucketing_mode"] == "shadow"
    assert row["bucketing_bucket"] == "test"
    assert row["bucketing_signature"]
