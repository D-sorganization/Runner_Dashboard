from __future__ import annotations

import ast
import inspect
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.ci_fix_canary_gate import (
    CanaryConfig,
    CanaryConfigError,
    ShadowSampleIntegrityError,
    evaluate_promotion_gate,
    load_canary_config,
    resolve_canary_route,
    write_canary_config_atomic,
)
from backend.ci_fix_shadow_buckets import UNCLASSIFIED

SCHEMA_SQL = """
CREATE TABLE ci_fix_shadow_buckets (
    repo TEXT, pr_number INTEGER, head_sha TEXT, run_id INTEGER,
    workflow_name TEXT, live_failure_type TEXT, bucket TEXT,
    fingerprint TEXT, recorded_at TEXT,
    UNIQUE(repo, pr_number, head_sha, run_id, workflow_name, fingerprint)
);
"""
BASE_TS = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)


def _seed_db(
    db_path: Path,
    count: int,
    *,
    age_s: float = 60.0,
    bucket: str = "test_failure",
    live_type: str = "test_failure",
    with_unique: bool = True,
) -> None:
    sql = SCHEMA_SQL
    if not with_unique:
        import re

        sql = re.sub(r",\s*UNIQUE\([^)]*\)", "", SCHEMA_SQL)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(sql)
        ts = (BASE_TS - timedelta(seconds=age_s)).isoformat()
        rows = [
            (
                "D-sorganization/Runner_Dashboard",
                5300 + i,
                f"{i:040x}",
                1000 + i,
                "ci-standard",
                live_type,
                bucket,
                f"fp-{i}",
                ts,
            )
            for i in range(count)
        ]
        conn.executemany("INSERT INTO ci_fix_shadow_buckets VALUES (?,?,?,?,?,?,?,?,?)", rows)


def test_promotion_gate_49_vs_50_clean_samples(tmp_path: Path) -> None:
    db49, db50 = tmp_path / "s49.db", tmp_path / "s50.db"
    _seed_db(db49, 49)
    _seed_db(db50, 50)
    r49 = evaluate_promotion_gate(db49, now_ts=BASE_TS.timestamp())
    r50 = evaluate_promotion_gate(db50, now_ts=BASE_TS.timestamp())
    assert r49.eligible is False and r49.clean_samples == 49
    assert "INSUFFICIENT_CLEAN_SAMPLES" in r49.blocking_reasons
    assert r50.eligible is True and r50.clean_samples == 50 and r50.blocking_reasons == ()


def test_refuses_poisoned_unclassified_stale_and_duplicate_samples(tmp_path: Path) -> None:
    db_stale = tmp_path / "stale.db"
    _seed_db(db_stale, 50, age_s=20 * 86400.0)
    st = evaluate_promotion_gate(db_stale, now_ts=BASE_TS.timestamp())
    assert st.eligible is False and st.stale_samples == 50 and st.clean_samples == 0

    db_uncl = tmp_path / "uncl.db"
    _seed_db(db_uncl, 50)
    with sqlite3.connect(db_uncl) as conn:
        conn.execute("UPDATE ci_fix_shadow_buckets SET bucket = ? WHERE run_id = 1000", (UNCLASSIFIED,))
    u = evaluate_promotion_gate(db_uncl, now_ts=BASE_TS.timestamp())
    assert u.eligible is False and u.unclassified_samples == 1

    db_dup = tmp_path / "dup.db"
    _seed_db(db_dup, 50, with_unique=False)
    with sqlite3.connect(db_dup) as conn:
        conn.execute("INSERT INTO ci_fix_shadow_buckets SELECT * FROM ci_fix_shadow_buckets LIMIT 1")
    with pytest.raises(ShadowSampleIntegrityError) as exc:
        evaluate_promotion_gate(db_dup, now_ts=BASE_TS.timestamp())
    assert exc.value.code in {"MISSING_UNIQUE_CONSTRAINT", "DUPLICATE_SHADOW_SAMPLE_KEY"}


def test_kill_switch_instant_fallback_without_restart_and_audit(tmp_path: Path) -> None:
    db, cfg, audit = tmp_path / "s50.db", tmp_path / "cfg.json", tmp_path / "audit.jsonl"
    _seed_db(db, 50)
    write_canary_config_atomic(cfg, {"enabled": True})
    d1 = resolve_canary_route(
        "ci-standard",
        "FAILED tests/unit/test_x.py::test_a",
        db_path=db,
        config_path=cfg,
        audit_path=audit,
        env={},
        now_ts=BASE_TS.timestamp(),
    )
    assert d1.route == "canary" and d1.kill_switch_on is True
    write_canary_config_atomic(cfg, {"enabled": False})
    d2 = resolve_canary_route(
        "ci-standard",
        "FAILED tests/unit/test_x.py::test_a",
        db_path=db,
        config_path=cfg,
        audit_path=audit,
        env={},
        now_ts=BASE_TS.timestamp(),
    )
    assert d2.route == "legacy_fallback" and d2.kill_switch_on is False
    events = [json.loads(line)["event"] for line in audit.read_text(encoding="utf-8").splitlines()]
    assert events == ["canary_enabled", "kill_switch_off_rollback"]


def test_config_reload_atomicity_and_edge_cases(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg.json"
    write_canary_config_atomic(cfg, {"enabled": True, "min_samples": 50})
    assert load_canary_config(cfg, env={}).enabled is True
    assert list(tmp_path.glob("*.tmp")) == []

    with pytest.raises(CanaryConfigError):
        write_canary_config_atomic(cfg, {"enabled": 1})
    assert load_canary_config(cfg, env={}).enabled is True

    with pytest.raises(CanaryConfigError):
        CanaryConfig(enabled=True, min_samples=True)  # type: ignore[arg-type]
    with pytest.raises(CanaryConfigError):
        CanaryConfig(enabled=True, max_age_seconds=float("nan"))
    nested = tmp_path / "deep.json"
    nested.write_text('{"a":' * 250 + "1" + "}" * 250, encoding="utf-8")
    with pytest.raises(CanaryConfigError):
        load_canary_config(nested, env={})
    bad_db = tmp_path / "corrupt.db"
    bad_db.write_bytes(b"not-a-sqlite-file")
    with pytest.raises(ShadowSampleIntegrityError):
        evaluate_promotion_gate(bad_db, now_ts=BASE_TS.timestamp())
    import backend.ci_fix_canary_gate as mod

    assert not any(isinstance(n, ast.Assert) for n in ast.walk(ast.parse(inspect.getsource(mod))))


def test_gate_recomputes_verdict_from_forged_records(tmp_path: Path) -> None:
    db = tmp_path / "forged.db"
    _seed_db(db, 50)
    assert evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp()).eligible is True
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE ci_fix_shadow_buckets SET bucket = ?, live_failure_type = ? WHERE run_id = 1000",
            (UNCLASSIFIED, "test_failure"),
        )
    forged = evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp())
    assert forged.eligible is False and forged.unclassified_samples == 1
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE ci_fix_shadow_buckets SET bucket = 'test_failure' WHERE run_id = 1000")
        conn.execute(
            "UPDATE ci_fix_shadow_buckets SET recorded_at = ? WHERE run_id = 1001", ("2020-01-01T00:00:00+00:00",)
        )
    stale = evaluate_promotion_gate(db, now_ts=BASE_TS.timestamp())
    assert stale.eligible is False and stale.stale_samples == 1 and stale.clean_samples == 49


def test_env_precedence_and_numeric_contracts(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg.json"
    write_canary_config_atomic(cfg, {"enabled": True})
    assert load_canary_config(cfg, env={"CI_FIX_CANARY_ENABLED": "0"}).enabled is False
    assert load_canary_config(tmp_path / "missing.json", env={"CI_FIX_CANARY_ENABLED": "on"}).enabled is True
    with pytest.raises(CanaryConfigError):
        load_canary_config(cfg, env={"CI_FIX_CANARY_ENABLED": "sometimes"})
    with pytest.raises(CanaryConfigError):
        CanaryConfig(enabled=True, max_age_seconds=10**400)  # type: ignore[arg-type]
    with pytest.raises(CanaryConfigError):
        CanaryConfig(enabled=1)  # type: ignore[arg-type]
    with pytest.raises(CanaryConfigError):
        evaluate_promotion_gate(tmp_path / "x.db", now_ts=float("inf"))
