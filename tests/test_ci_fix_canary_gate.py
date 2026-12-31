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
                "test",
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


def _seed_pairs(db_path: Path, pairs: list[tuple[str, str]]) -> None:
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
                live,
                bucket,
                f"fp-{i}",
                ts,
            )
            for i, (live, bucket) in enumerate(pairs)
        ]
        conn.executemany("INSERT INTO ci_fix_shadow_buckets VALUES (?,?,?,?,?,?,?,?,?)", rows)


def test_catch_all_test_live_agrees_with_detailed_buckets_from_real_classifiers(tmp_path: Path) -> None:
    """Pairs produced by classify_failure_type + bucket_ci_failure must be clean (#5658 review 2)."""
    from backend.ci_fix_dispatch import classify_failure_type
    from backend.ci_fix_shadow_buckets import bucket_ci_failure

    logs = [
        "FAILED tests/unit/test_x.py::test_a - assert 1 == 2",
        "backend/a.py:3: error: Incompatible return value type  [return-value]",
        "ERROR: No matching distribution found for foo==9",
        "The job has exceeded the maximum execution time of 30 minutes.",
    ]
    pairs: list[tuple[str, str]] = []
    for log_text in logs:
        live = classify_failure_type("CI Standard", log_text)
        bucket = bucket_ci_failure("CI Standard", log_text).bucket
        assert live == "test"  # the live classifier's catch-all
        pairs.extend([(live, bucket)] * 13)
    db = tmp_path / "pairs.db"
    _seed_pairs(db, pairs[:50])
    result = evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp())
    assert result.disagreement_samples == 0
    assert result.clean_samples == 50
    assert result.eligible is True


@pytest.mark.parametrize(
    ("live", "bucket"),
    [
        ("logic", "lint_format"),
        ("unknown", "merge_conflict"),
        ("tests", "lint_format"),
        ("security", "test_failure"),
        ("spec", "lint_format"),
        ("test", "lint_format"),
        ("lint", "test_failure"),
        ("test", "runner_infra"),
        ("test_failure", "test_failure"),
    ],
)
def test_unmapped_or_mismatched_live_values_are_disagreements(tmp_path: Path, live: str, bucket: str) -> None:
    db = tmp_path / "bad.db"
    _seed_pairs(db, [(live, bucket)] * 50)
    result = evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp())
    assert result.eligible is False
    assert result.clean_samples == 0
    assert result.disagreement_samples == 50


def test_semantically_mapped_live_values_agree(tmp_path: Path) -> None:
    db = tmp_path / "mapped.db"
    _seed_pairs(
        db,
        [("infra", "runner_infra")] * 17 + [("lint", "lint_format")] * 17 + [("conflict", "merge_conflict")] * 16,
    )
    result = evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp())
    assert result.eligible is True
    assert result.clean_samples == 50


def test_overflow_recorded_at_is_malformed_and_never_raises_through_route(tmp_path: Path) -> None:
    from backend.ci_fix_dispatch import _maybe_route_ci_fix_canary

    db = tmp_path / "overflow.db"
    _seed_pairs(db, [("test", "test_failure")] * 50)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE ci_fix_shadow_buckets SET recorded_at = '0001-01-01T00:00:00+01:00' WHERE run_id = 1000")
    with pytest.raises(ShadowSampleIntegrityError) as exc:
        evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp())
    assert exc.value.code == "MALFORMED_SHADOW_SAMPLE"
    decision = _maybe_route_ci_fix_canary(
        "ci-standard",
        "FAILED tests/unit/test_x.py::test_a",
        db_path=db,
        env={"CI_FIX_CANARY_ENABLED": "1"},
        now_ts=BASE_TS.timestamp(),
    )
    assert decision.route == "legacy_fallback"
    assert decision.reason_code == "MALFORMED_SHADOW_SAMPLE"


def test_maybe_route_never_raises_on_os_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import ci_fix_canary_gate

    from backend.ci_fix_dispatch import _maybe_route_ci_fix_canary

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(ci_fix_canary_gate, "resolve_canary_route", _boom)
    decision = _maybe_route_ci_fix_canary("ci-standard", "FAILED tests/unit/test_x.py::test_a", env={})
    assert decision.route == "legacy_fallback"


def test_error_fallback_decision_and_audit_preserve_kill_switch_on(tmp_path: Path) -> None:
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
    assert decision.kill_switch_on is True
    (event,) = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    assert event["event"] == "canary_error_fallback"
    assert event["kill_switch_on"] is True


def test_config_without_enabled_key_does_not_veto_env_on(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg.json"
    cfg.write_text('{"min_samples": 50}', encoding="utf-8")
    assert load_canary_config(cfg, env={"CI_FIX_CANARY_ENABLED": "1"}).enabled is True
    cfg.write_text('{"enabled": false}', encoding="utf-8")
    assert load_canary_config(cfg, env={"CI_FIX_CANARY_ENABLED": "1"}).enabled is False
