"""Unit tests for backend/barb_failover.py (#5173).

Synthetic fixtures only: verify contracts, boundary checks, and env-loading
helpers without performing or simulating a physical failover drill.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.barb_failover import (
    _MAX_MEASURE_MINUTES,
    RECORD_ENV,
    BarbFailoverRecordError,
    build_record,
    compute_measurements,
    drill_scope_from_env,
    drill_scope_from_record,
    load_record_file,
    load_record_from_env,
    status_from_env,
    status_from_record,
    verify_record,
)

RAW = {
    "authority_host": "barb-primary",
    "standby_host": "barb-standby",
    "authority_down_at": "2026-12-20T12:00:00+00:00",
    "standby_accepting_at": "2026-12-20T12:30:00+00:00",
    "last_committed_at_before_down": "2026-12-20T11:45:00+00:00",
    "operator": "dieter",
    "dieter_go_ahead": True,
}


def test_compute_measurements_rejects_same_authority_and_standby_host() -> None:
    same = {**RAW, "standby_host": "barb-primary"}
    with pytest.raises(BarbFailoverRecordError, match="standby_host"):
        compute_measurements(same)

    padded = {**RAW, "authority_host": " barb-primary ", "standby_host": "barb-primary"}
    with pytest.raises(BarbFailoverRecordError, match="standby_host"):
        compute_measurements(padded)


def test_compute_measurements_rejects_out_of_range_durations() -> None:
    down = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    too_long = down + timedelta(minutes=_MAX_MEASURE_MINUTES + 1)
    with pytest.raises(BarbFailoverRecordError, match="rto_measured_minutes"):
        compute_measurements(
            {
                **RAW,
                "authority_down_at": down.isoformat(),
                "standby_accepting_at": too_long.isoformat(),
            }
        )

    too_old = down - timedelta(minutes=_MAX_MEASURE_MINUTES + 1)
    with pytest.raises(BarbFailoverRecordError, match="rpo_measured_minutes"):
        compute_measurements(
            {
                **RAW,
                "authority_down_at": down.isoformat(),
                "last_committed_at_before_down": too_old.isoformat(),
            }
        )


def test_load_record_file_missing_directory_and_invalid_json(tmp_path: Path) -> None:
    assert load_record_file(str(tmp_path / "does-not-exist.json")) is None

    with pytest.raises(BarbFailoverRecordError, match="directory"):
        load_record_file(str(tmp_path))

    non_dict = tmp_path / "list.json"
    non_dict.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    with pytest.raises(BarbFailoverRecordError, match="JSON object"):
        load_record_file(str(non_dict))

    valid = tmp_path / "valid.json"
    record = build_record(**RAW)
    valid.write_text(json.dumps(record), encoding="utf-8")
    assert load_record_file(str(valid)) == record


def test_build_verify_and_status_roundtrip() -> None:
    record = build_record(**RAW)
    verified = verify_record(record)
    assert verified["rto_measured_minutes"] == pytest.approx(30.0)
    assert verified["rpo_measured_minutes"] == pytest.approx(15.0)

    status = status_from_record(record)
    assert status["drill_recorded"] is True
    assert status["rto_measured_minutes"] == pytest.approx(30.0)
    assert status["rpo_measured_minutes"] == pytest.approx(15.0)

    scope = drill_scope_from_record(record)
    assert scope == {
        "rto_measured_minutes": pytest.approx(30.0),
        "rpo_measured_minutes": pytest.approx(15.0),
        "drill_recorded": True,
    }


def test_env_helpers_unset_valid_forged_and_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(RECORD_ENV, raising=False)
    assert load_record_from_env() is None
    assert status_from_env()["drill_recorded"] is False
    assert status_from_env()["rto_measured_minutes"] is None
    assert drill_scope_from_env() == {
        "rto_measured_minutes": None,
        "rpo_measured_minutes": None,
        "drill_recorded": False,
    }

    good = tmp_path / "good.json"
    good.write_text(json.dumps(build_record(**RAW)), encoding="utf-8")
    monkeypatch.setenv(RECORD_ENV, str(good))
    assert status_from_env()["rto_measured_minutes"] == pytest.approx(30.0)
    assert drill_scope_from_env()["drill_recorded"] is True

    forged = build_record(**RAW)
    forged["rto_measured_minutes"] = 0.01
    bad = tmp_path / "forged.json"
    bad.write_text(json.dumps(forged), encoding="utf-8")
    monkeypatch.setenv(RECORD_ENV, str(bad))
    invalid_status = status_from_env()
    assert invalid_status["rto_measured_minutes"] is None
    assert invalid_status["drill_recorded"] is False
    assert invalid_status["record_invalid"] is True
    assert drill_scope_from_env() == {
        "rto_measured_minutes": None,
        "rpo_measured_minutes": None,
        "drill_recorded": False,
        "record_invalid": True,
    }

    monkeypatch.setenv(RECORD_ENV, str(tmp_path))
    assert status_from_env()["record_invalid"] is True
    assert drill_scope_from_env()["record_invalid"] is True


def test_overflow_and_recursion_inputs_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    huge = build_record(**RAW)
    huge["rto_measured_minutes"] = 10**400
    huge_path = tmp_path / "huge.json"
    huge_path.write_text(json.dumps(huge), encoding="utf-8")

    with pytest.raises(BarbFailoverRecordError, match="rto_measured_minutes"):
        verify_record(huge)

    monkeypatch.setenv(RECORD_ENV, str(huge_path))
    huge_status = status_from_env()
    assert huge_status["rto_measured_minutes"] is None
    assert huge_status["rpo_measured_minutes"] is None
    assert huge_status["drill_recorded"] is False
    assert huge_status["record_invalid"] is True

    nested_path = tmp_path / "nested.json"
    nested_path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")

    with pytest.raises(BarbFailoverRecordError, match="nested"):
        load_record_file(str(nested_path))

    monkeypatch.setenv(RECORD_ENV, str(nested_path))
    nested_status = status_from_env()
    assert nested_status["rto_measured_minutes"] is None
    assert nested_status["rpo_measured_minutes"] is None
    assert nested_status["drill_recorded"] is False
    assert nested_status["record_invalid"] is True
