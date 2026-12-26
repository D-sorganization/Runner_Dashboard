"""CI-failure bucketing pilot PR 1: deterministic buckets, recorded in shadow mode only (#5304)."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import ci_fix_attempt_store
import ci_fix_dispatch
import ci_fix_service
import ci_fix_shadow_buckets as shadow
import pytest
from identity import Principal

CALLER = Principal(id="op", type="human", name="Op", roles=["operator"], scopes=["remediation.dispatch"])
TEST_LOG = "2026-12-23T18:00:01.1234567Z FAILED tests/test_a.py::test_x - assert 1 == 2"


@pytest.mark.parametrize(
    ("log_text", "bucket"),
    [
        ("CONFLICT (content): Merge conflict in SPEC.md", "merge_conflict"),
        ("OSError: [Errno 28] No space left on device", "runner_infra"),
        (TEST_LOG, "test_failure"),
        ("\x1b[31mFAILED tests/test_a.py::test_x\x1b[0m", "test_failure"),
        ("ERROR: No matching distribution found for foo==9", "dependency_install"),
        ("The job running on runner x has exceeded the maximum execution time of 30 minutes.", "timeout"),
        ("backend/a.py:3: error: Incompatible return value type  [return-value]", "type_check"),
        ("src/a.ts(3,1): error TS2322: Type 'x' is not assignable", "type_check"),
        ("backend/a.py:3:1: F401 `os` imported but unused", "lint_format"),
        ("Would reformat: backend/a.py", "lint_format"),
        ("Process completed with exit code 1.", "unclassified"),
        ("", "unclassified"),
    ],
)
def test_each_failure_shape_has_one_bucket(log_text: str, bucket: str) -> None:
    assert shadow.bucket_ci_failure("CI Standard", log_text).bucket == bucket


def test_fingerprint_ignores_run_noise_and_order_but_not_the_cause() -> None:
    other = "2026-12-24T09:30:00.7654321Z FAILED tests/test_b.py::test_y"
    first = shadow.bucket_ci_failure("CI Standard", f"{TEST_LOG}\n{other}")
    rerun = shadow.bucket_ci_failure("CI Nightly", f"{other}\n{TEST_LOG.replace('18:00:01', '19:11:42')}")
    assert first == rerun
    assert first.fingerprint != shadow.bucket_ci_failure("CI Standard", TEST_LOG).fingerprint

    a = shadow.bucket_ci_failure("x", "/tmp/run-123/a: No space left on device")
    b = shadow.bucket_ci_failure("x", "/tmp/run-987/a: No space left on device")
    assert a.fingerprint == b.fingerprint


def test_unclassified_failures_of_different_workflows_never_share_a_bucket_key() -> None:
    assert shadow.bucket_ci_failure("A", "?").fingerprint != shadow.bucket_ci_failure("B", "?").fingerprint


@pytest.fixture
def dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run one dispatch against isolated stores; returns ``(result, launched commands)``."""
    db = tmp_path / "locks.db"
    store = ci_fix_attempt_store.CIFixAttemptStore(db)
    monkeypatch.setattr(ci_fix_service, "GLOBAL_CI_FIX_LOCK_MGR", ci_fix_dispatch.CIFixLockManager(path=db))
    monkeypatch.setattr(ci_fix_service, "global_ci_fix_attempt_store", lambda: store)
    monkeypatch.setattr(ci_fix_dispatch, "DEFAULT_AUDIT_PATH", tmp_path / "audit.json")
    monkeypatch.setattr(
        ci_fix_service, "available_providers", lambda: dict.fromkeys(("claude", "codex", "antigravity"), True)
    )

    def _run(pr: int = 7, **fields: Any) -> tuple[dict[str, Any], list[Any]]:
        commands: list[Any] = []

        async def _launch(cmd: Any, caller: Principal) -> dict[str, Any]:
            commands.append(cmd)
            return {"run": {"id": ""}}

        values = {"workflow_name": "CI Standard", "run_id": 11, "log_tail": TEST_LOG, "head_sha": "abc1234", **fields}
        req = ci_fix_service.CIFixDispatchRequest(repo="Demo", pr_number=pr, branch="feat/x", **values)
        result = asyncio.run(ci_fix_service.dispatch_ci_fix(req, CALLER, launcher=_launch))
        ci_fix_service.GLOBAL_CI_FIX_LOCK_MGR.release("Demo", pr)
        return result, commands

    return _run


def test_dispatch_records_one_sample_per_observed_failure(dispatch: Any) -> None:
    dispatch()
    dispatch()  # same run seen again (redelivery or sweep) is not new evidence
    dispatch(pr=8, run_id=12, log_tail="")
    summary = shadow.shadow_summary()
    assert summary["samples"] == 2
    assert summary["classified"] == 1
    assert summary["by_bucket"]["test_failure"] == 1
    assert summary["by_bucket"]["unclassified"] == 1
    assert set(summary["by_bucket"]) == set(shadow.BUCKETS)


def test_shadow_failure_never_changes_the_dispatch(dispatch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    healthy, healthy_cmds = dispatch(pr=7)

    def _boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("bucketer bug")

    monkeypatch.setattr(shadow, "bucket_ci_failure", _boom)
    broken, broken_cmds = dispatch(pr=9)
    assert broken["route"] == healthy["route"]
    assert len(broken_cmds) == len(healthy_cmds) == 1
    assert broken_cmds[0].provider == healthy_cmds[0].provider
    assert shadow.shadow_summary()["samples"] == 1


def test_samples_never_store_log_text(dispatch: Any) -> None:
    dispatch(log_tail="token=hunter2 No space left on device")
    with sqlite3.connect(shadow.shadow_db_path()) as db:
        rows = db.execute("SELECT * FROM ci_fix_shadow_buckets").fetchall()
    assert len(rows) == 1
    assert "hunter2" not in repr(rows)


def test_conflict_dispatch_is_sampled_as_merge_conflict(dispatch: Any) -> None:
    dispatch(kind="merge_conflict", from_queue=True, log_tail="", workflow_name="", run_id=None)
    summary = shadow.shadow_summary()
    assert summary["samples"] == 1
    assert summary["by_bucket"]["merge_conflict"] == 1


def test_refused_dispatches_are_not_sampled(dispatch: Any) -> None:
    launched = 0
    for run_id in range(1, 7):
        try:
            dispatch(run_id=run_id)
            launched += 1
        except ci_fix_service.CIFixAttemptCapError:
            pass
    assert 0 < launched < 6
    assert shadow.shadow_summary()["samples"] == launched


def test_failed_launch_is_not_sampled(dispatch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_fix_service, "available_providers", dict)
    with pytest.raises(ci_fix_service.CIFixLaunchUnavailableError):
        dispatch()
    assert shadow.shadow_summary()["samples"] == 0


def test_contended_store_does_not_stall_the_event_loop(dispatch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    writer_threads: list[int] = []
    release = threading.Event()

    def _slow_write(**_: Any) -> None:
        writer_threads.append(threading.get_ident())
        release.wait(timeout=5)

    monkeypatch.setattr(shadow, "record_shadow_sample", _slow_write)

    async def _scenario() -> None:
        async def _launch(cmd: Any, caller: Principal) -> dict[str, Any]:
            return {"run": {"id": ""}}

        req = ci_fix_service.CIFixDispatchRequest(repo="Demo", pr_number=7, branch="feat/x", log_tail=TEST_LOG)
        started = time.monotonic()
        await ci_fix_service.dispatch_ci_fix(req, CALLER, launcher=_launch)
        elapsed = time.monotonic() - started
        release.set()
        assert elapsed < 2

    asyncio.run(_scenario())
    assert writer_threads and writer_threads[0] != threading.get_ident()


@pytest.mark.parametrize(
    "summary",
    [
        "ERROR tests/test_db.py - ImportError: no module named db",
        "ERROR tests/test_db.py::TestDB::test_connect - RuntimeError: fixture unavailable",
        "FAILED tests/test_a.py::test_value[two words] - assert 0",
        "FAILED tests/test_a.py::test_value[1 - 2] - assert 0",
    ],
)
def test_pytest_summary_retains_the_node_id_without_the_reason(summary: str) -> None:
    node, _, _ = summary.rpartition(" - ")
    expected = shadow.bucket_ci_failure("CI", node)
    assert expected.bucket == "test_failure"
    assert shadow.bucket_ci_failure("CI", summary) == expected
    assert shadow.bucket_ci_failure("Other", f"2026-12-23T18:00:01Z {node} - different details") == expected


def test_mixed_pytest_summary_fingerprints_every_distinct_node() -> None:
    error = "ERROR tests/test_db.py::test_connect[pool 12] - failed setup"
    mixed = shadow.bucket_ci_failure("CI", f"{TEST_LOG}\n{error}")
    assert mixed != shadow.bucket_ci_failure("CI", TEST_LOG)
    assert mixed != shadow.bucket_ci_failure("CI", f"{TEST_LOG}\n{error.replace('12', '13')}")
    assert mixed == shadow.bucket_ci_failure("CI", f"{error}\n{TEST_LOG}\n{error}")


@pytest.mark.parametrize("line", ["ERROR cache - connection lost", "ERROR could not read tests/test_a.py - missing"])
def test_other_diagnostics_are_not_pytest_summaries(line: str) -> None:
    assert shadow.bucket_ci_failure("CI", line).bucket == shadow.UNCLASSIFIED


def test_pytest_error_reaches_shadow_evidence_without_changing_live_extraction(dispatch: Any) -> None:
    error = "ERROR tests/test_db.py::test_connect - RuntimeError: setup failed"
    result, commands = dispatch(log_tail=error)
    assert result["failing_tests"] == []
    assert len(commands) == 1
    summary = shadow.shadow_summary()
    assert summary["classified"] == 1
    assert summary["by_bucket"]["test_failure"] == 1


def test_pytest_parameter_separator_is_part_of_the_id() -> None:
    first = "FAILED tests/test_a.py::test_value[1 - 2] - assert 0"
    second = first.replace("2]", "3]")
    assert shadow.bucket_ci_failure("CI", first) != shadow.bucket_ci_failure("CI", second)


@pytest.mark.parametrize(
    ("log_text", "bucket"),
    [
        ("FAILED tests/test_merge.py::test_resolves_conflict - assert False", "test_failure"),
        ("Checking for conflicts completed", shadow.UNCLASSIFIED),
        ("CONFLICT (content): Merge conflict in SPEC.md", "merge_conflict"),
    ],
)
def test_live_conflict_guess_does_not_decide_the_shadow_bucket(dispatch: Any, log_text: str, bucket: str) -> None:
    assert ci_fix_dispatch.classify_failure_type("CI Standard", log_text) == "conflict"
    _, commands = dispatch(log_tail=log_text)
    assert len(commands) == 1
    assert shadow.shadow_summary()["by_bucket_and_live_type"] == {bucket: {"conflict": 1}}


def test_distinct_failed_conflict_tests_keep_their_own_fingerprints(dispatch: Any) -> None:
    for name in ("test_conflict", "test_conflict_retry"):
        dispatch(log_tail=f"FAILED tests/test_merge.py::{name}")
    assert shadow.shadow_summary()["by_bucket_and_live_type"] == {"test_failure": {"conflict": 2}}
