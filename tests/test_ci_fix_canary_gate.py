"""Contract tests for ``backend/ci_fix_canary_gate.py`` (#5305, PR #5658).

Companion to ``tests/unit/test_ci_fix_canary_5305.py``: covers the
fail-closed defaults, env kill-switch tokens, disagreement/future-skew
rejection, and error fallback to the legacy route.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.ci_fix_canary_gate import (
    CanaryConfig,
    CanaryConfigError,
    ShadowSampleIntegrityError,
    append_audit_receipt,
    evaluate_promotion_gate,
    load_canary_config,
    resolve_canary_route,
)

SCHEMA_SQL = """
CREATE TABLE ci_fix_shadow_buckets (
    repo TEXT, pr_number INTEGER, head_sha TEXT, run_id INTEGER,
    workflow_name TEXT, live_failure_type TEXT, bucket TEXT,
    fingerprint TEXT, recorded_at TEXT,
    UNIQUE(repo, pr_number, head_sha, run_id, workflow_name, fingerprint)
);
"""
BASE_TS = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)


def _seed_db(db_path: Path, count: int = 50) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        ts = (BASE_TS - timedelta(seconds=60)).isoformat()
        rows = [
            (
                "D-sorganization/Runner_Dashboard",
                5300 + i,
                f"{i:040x}",
                1000 + i,
                "ci-standard",
                "test_failure",
                "test_failure",
                f"fp-{i}",
                ts,
            )
            for i in range(count)
        ]
        conn.executemany("INSERT INTO ci_fix_shadow_buckets VALUES (?,?,?,?,?,?,?,?,?)", rows)


def test_defaults_fail_closed_without_config_or_env() -> None:
    cfg = load_canary_config(None, env={})
    assert cfg.enabled is False
    assert cfg.min_samples == 50
    assert cfg.max_unclassified == 0
    assert cfg.max_disagreements == 0


@pytest.mark.parametrize("token", ["1", "true", "TRUE", " on ", "yes"])
def test_env_kill_switch_on_tokens(token: str) -> None:
    assert load_canary_config(None, env={"CI_FIX_CANARY_ENABLED": token}).enabled is True


@pytest.mark.parametrize("token", ["0", "false", "OFF", " no "])
def test_env_kill_switch_off_tokens(token: str) -> None:
    assert load_canary_config(None, env={"CI_FIX_CANARY_ENABLED": token}).enabled is False


def test_env_kill_switch_invalid_token_fails_closed() -> None:
    with pytest.raises(CanaryConfigError) as exc:
        load_canary_config(None, env={"CI_FIX_CANARY_ENABLED": "maybe"})
    assert exc.value.code == "INVALID_ENV_FLAG"


def test_config_rejects_lowered_sample_floor_and_bool_counts() -> None:
    with pytest.raises(CanaryConfigError):
        CanaryConfig(enabled=True, min_samples=49)
    with pytest.raises(CanaryConfigError):
        CanaryConfig(enabled=True, max_unclassified=True)  # type: ignore[arg-type]
    with pytest.raises(CanaryConfigError):
        CanaryConfig(enabled=True, max_age_seconds=0)


def test_load_config_rejects_non_object_and_constant_json(tmp_path: Path) -> None:
    bad = tmp_path / "list.json"
    bad.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(CanaryConfigError):
        load_canary_config(bad, env={})
    nan_cfg = tmp_path / "nan.json"
    nan_cfg.write_text('{"enabled": true, "max_age_seconds": NaN}', encoding="utf-8")
    with pytest.raises(CanaryConfigError):
        load_canary_config(nan_cfg, env={})


def test_evaluate_missing_shadow_db_raises(tmp_path: Path) -> None:
    with pytest.raises(ShadowSampleIntegrityError) as exc:
        evaluate_promotion_gate(tmp_path / "absent.db", now_ts=BASE_TS.timestamp())
    assert exc.value.code == "CORRUPT_SHADOW_DB"


def test_evaluate_counts_live_bucket_disagreement(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    _seed_db(db)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE ci_fix_shadow_buckets SET live_failure_type = 'lint' WHERE run_id = 1000")
    result = evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp())
    assert result.eligible is False
    assert result.disagreement_samples == 1
    assert result.clean_samples == 49
    assert "DISAGREEMENT_THRESHOLD_EXCEEDED" in result.blocking_reasons


def test_evaluate_rejects_future_skewed_sample(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    _seed_db(db)
    future = (BASE_TS + timedelta(hours=1)).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE ci_fix_shadow_buckets SET recorded_at = ? WHERE run_id = 1000", (future,))
    with pytest.raises(ShadowSampleIntegrityError) as exc:
        evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp())
    assert exc.value.code == "FUTURE_SKEWED_SHADOW_SAMPLE"


def test_resolve_kill_switch_off_never_touches_shadow_db(tmp_path: Path) -> None:
    decision = resolve_canary_route(
        "ci-standard",
        "FAILED tests/unit/test_x.py::test_a",
        db_path=tmp_path / "absent.db",
        env={"CI_FIX_CANARY_ENABLED": "0"},
        now_ts=BASE_TS.timestamp(),
    )
    assert decision.route == "legacy_fallback"
    assert decision.kill_switch_on is False
    assert decision.reason_code == "KILL_SWITCH_OFF"


def test_resolve_error_falls_back_to_legacy_and_audits(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    decision = resolve_canary_route(
        "ci-standard",
        "FAILED tests/unit/test_x.py::test_a",
        db_path=tmp_path / "absent.db",
        audit_path=audit,
        env={"CI_FIX_CANARY_ENABLED": "1"},
        now_ts=BASE_TS.timestamp(),
    )
    assert decision.route == "legacy_fallback"
    assert decision.reason_code == "CORRUPT_SHADOW_DB"
    events = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    assert [e["event"] for e in events] == ["canary_error_fallback"]


def test_append_audit_receipt_without_path_is_noop() -> None:
    append_audit_receipt(None, event="ignored", route="legacy_fallback")
