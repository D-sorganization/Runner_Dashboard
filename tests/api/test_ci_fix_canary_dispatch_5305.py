"""Canary wiring through the real dispatch entry point (#5305, PR #5658 review 1).

``dispatch_ci_fix`` must consult the kill-switched canary gate on every dispatch:
switch ON + gate eligible routes by the shadow bucket (lint_format -> cheap lint
tier instead of the live classifier's catch-all ``test`` tier); switch OFF or any
gate error falls back to the legacy live-failure-type route without raising.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import ci_fix_attempt_store
import ci_fix_dispatch
import ci_fix_service
import ci_fix_shadow_buckets as shadow
import pytest
from identity import Principal

CALLER = Principal(id="op", type="human", name="Op", roles=["operator"], scopes=["remediation.dispatch"])
# Live classifier: "test" (catch-all, workflow "CI Standard" has no lint hint).
# Shadow bucketer: "lint_format" (ruff-style source line).
LINT_LOG = "backend/a.py:3:1: F401 `os` imported but unused"

SCHEMA_SQL = """
CREATE TABLE ci_fix_shadow_buckets (
    repo TEXT, pr_number INTEGER, head_sha TEXT, run_id INTEGER,
    workflow_name TEXT, live_failure_type TEXT, bucket TEXT,
    fingerprint TEXT, recorded_at TEXT,
    UNIQUE(repo, pr_number, head_sha, run_id, workflow_name, fingerprint)
);
"""


def _seed_clean_samples(db_path: Path, count: int = 50) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ts = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    with sqlite3.connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.executemany(
            "INSERT INTO ci_fix_shadow_buckets VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    "D-sorganization/Runner_Dashboard",
                    5300 + i,
                    f"{i:040x}",
                    1000 + i,
                    "CI Standard",
                    "test",
                    "test_failure",
                    f"fp-{i}",
                    ts,
                )
                for i in range(count)
            ],
        )


@pytest.fixture
def dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    db = tmp_path / "locks.db"
    store = ci_fix_attempt_store.CIFixAttemptStore(db)
    monkeypatch.setattr(ci_fix_service, "GLOBAL_CI_FIX_LOCK_MGR", ci_fix_dispatch.CIFixLockManager(path=db))
    monkeypatch.setattr(ci_fix_service, "global_ci_fix_attempt_store", lambda: store)
    monkeypatch.setattr(ci_fix_dispatch, "DEFAULT_AUDIT_PATH", tmp_path / "audit.json")
    monkeypatch.setattr(
        ci_fix_service, "available_providers", lambda: dict.fromkeys(("claude", "codex", "antigravity"), True)
    )
    monkeypatch.setenv("CI_FIX_CANARY_CONFIG", str(tmp_path / "canary.json"))
    monkeypatch.setenv("CI_FIX_CANARY_AUDIT", str(tmp_path / "canary.jsonl"))
    shadow_db = shadow.shadow_db_path()
    _seed_clean_samples(shadow_db)

    def _run(**fields: Any) -> dict[str, Any]:
        async def _launch(cmd: Any, caller: Principal) -> dict[str, Any]:
            return {"run": {"id": ""}}

        values = {"workflow_name": "CI Standard", "run_id": 11, "log_tail": LINT_LOG, "head_sha": "abc1234", **fields}
        req = ci_fix_service.CIFixDispatchRequest(repo="Demo", pr_number=7, branch="feat/x", **values)
        result = asyncio.run(ci_fix_service.dispatch_ci_fix(req, CALLER, launcher=_launch))
        ci_fix_service.GLOBAL_CI_FIX_LOCK_MGR.release("Demo", 7)
        return result

    return _run


def test_canary_on_and_gate_eligible_routes_by_bucket(dispatch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_FIX_CANARY_ENABLED", "1")
    result = dispatch()
    assert result["canary"]["route"] == "canary"
    assert result["canary"]["bucket"] == "lint_format"
    # Bucket-derived lint routing replaces the live catch-all "test" routing.
    assert result["route"]["tier"] == "cheap"
    assert result["failure_type"] == "test"  # live telemetry unchanged


def test_canary_switch_off_keeps_legacy_routing(dispatch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_FIX_CANARY_ENABLED", "0")
    result = dispatch()
    assert result["canary"]["route"] == "legacy_fallback"
    assert result["canary"]["reason_code"] == "KILL_SWITCH_OFF"
    assert result["route"]["tier"] == "cli"


def test_canary_gate_error_falls_back_without_raising(
    dispatch: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CI_FIX_CANARY_ENABLED", "1")
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(tmp_path / "absent.db"))
    result = dispatch()
    assert result["canary"]["route"] == "legacy_fallback"
    assert result["canary"]["reason_code"] == "CORRUPT_SHADOW_DB"
    assert result["route"]["tier"] == "cli"
