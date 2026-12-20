"""Tests for Barb authority failover drill recording (#5173).

Synthetic fixtures only: they prove the recording/verification arithmetic,
never a physical drill. The drill itself stays manual-only and deferred.
"""

from __future__ import annotations

import copy
import math
from pathlib import Path

import pytest
from barb_failover import (
    BarbFailoverRecordError,
    build_record,
    status_from_record,
    verify_record,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

RAW = {
    "authority_host": "barb-primary",
    "standby_host": "barb-standby",
    "authority_down_at": "2026-12-20T12:00:00+00:00",
    "standby_accepting_at": "2026-12-20T12:30:00+00:00",
    "last_committed_at_before_down": "2026-12-20T11:45:00+00:00",
    "operator": "dieter",
    "dieter_go_ahead": True,
}


def test_status_is_null_until_drill_recorded() -> None:
    status = status_from_record(None)
    assert status["rto_measured_minutes"] is None
    assert status["rpo_measured_minutes"] is None
    assert status["drill_recorded"] is False
    assert status["manual_only"] is True
    assert status["auto_promotion"] is False


def test_build_and_verify_recomputes_rto_rpo() -> None:
    record = build_record(**RAW)
    assert record["rto_measured_minutes"] == pytest.approx(30.0)
    assert record["rpo_measured_minutes"] == pytest.approx(15.0)
    verified = verify_record(record)
    assert verified["rto_measured_minutes"] == pytest.approx(30.0)
    status = status_from_record(record)
    assert status["rto_measured_minutes"] == pytest.approx(30.0)
    assert status["drill_recorded"] is True


def test_forged_record_is_rejected_by_verifier() -> None:
    forged = build_record(**RAW)
    forged["rto_measured_minutes"] = 0.01  # attacker-claimed instant failover
    with pytest.raises(BarbFailoverRecordError, match="rto_measured_minutes"):
        verify_record(forged)
    with pytest.raises(BarbFailoverRecordError):
        status_from_record(forged)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(dieter_go_ahead=False),
        lambda r: r.update(dieter_go_ahead=1),  # bool-as-int must not pass
        lambda r: r.update(authority_down_at="2026-12-20T12:00:00"),  # naive tz
        lambda r: r.update(standby_accepting_at="2026-12-20T11:00:00+00:00"),
        lambda r: r.update(last_committed_at_before_down="2026-12-20T12:30:00+00:00"),
        lambda r: r.update(operator=""),
        lambda r: r.update(rto_measured_minutes=math.nan),
        lambda r: r.update(rto_measured_minutes=math.inf),
        lambda r: r.update(rto_measured_minutes=True),
        lambda r: r.update(rpo_measured_minutes=-1.0),
        lambda r: r.pop("standby_host"),
    ],
)
def test_invalid_records_rejected(mutate) -> None:  # type: ignore[no-untyped-def]
    record = build_record(**RAW)
    mutate(record)
    with pytest.raises(BarbFailoverRecordError):
        verify_record(record)


def test_build_rejects_without_dieter_go_ahead() -> None:
    with pytest.raises(BarbFailoverRecordError):
        build_record(**{**RAW, "dieter_go_ahead": False})


def test_catalog_and_runbook_name_barb_failover_artifacts() -> None:
    catalog = (REPO_ROOT / "docs" / "planning" / "deferred-validation.json").read_text(encoding="utf-8")
    assert "5173" in catalog
    assert "docs/operations/barb-authority-failover.md" in catalog
    assert "scripts/barb_failover.py" in catalog
    runbook = (REPO_ROOT / "docs" / "operations" / "barb-authority-failover.md").read_text(encoding="utf-8")
    assert "rto_measured_minutes" in runbook
    assert "never" in runbook.lower() and "simulat" in runbook.lower()


def test_script_verify_rejects_forged_file(tmp_path: Path) -> None:
    import json
    import subprocess
    import sys

    forged = build_record(**RAW)
    forged["rpo_measured_minutes"] = 0.0
    path = tmp_path / "record.json"
    path.write_text(json.dumps(forged), encoding="utf-8")
    good = build_record(**RAW)
    good_path = tmp_path / "good.json"
    good_path.write_text(json.dumps(good), encoding="utf-8")
    script = REPO_ROOT / "scripts" / "barb_failover.py"
    bad = subprocess.run(
        [sys.executable, str(script), "drill-verify", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert bad.returncode != 0
    ok = subprocess.run(
        [sys.executable, str(script), "drill-verify", str(good_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr


def test_status_endpoint_null_without_record(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("BARB_FAILOVER_RECORD", raising=False)
    from routers.barb import barb_status

    payload = barb_status(None)
    assert payload["rto_measured_minutes"] is None
    assert payload["drill_recorded"] is False


def test_status_endpoint_valid_and_forged_record(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    import json

    from routers.barb import barb_status

    good = tmp_path / "good.json"
    good.write_text(json.dumps(build_record(**RAW)), encoding="utf-8")
    monkeypatch.setenv("BARB_FAILOVER_RECORD", str(good))
    valid_payload = barb_status(None)
    assert valid_payload["rto_measured_minutes"] == pytest.approx(30.0)
    assert valid_payload["rpo_measured_minutes"] == pytest.approx(15.0)
    assert valid_payload["drill_recorded"] is True
    assert "record_invalid" not in valid_payload

    forged = build_record(**RAW)
    forged["rto_measured_minutes"] = 0.01
    bad = tmp_path / "forged.json"
    bad.write_text(json.dumps(forged), encoding="utf-8")
    monkeypatch.setenv("BARB_FAILOVER_RECORD", str(bad))
    invalid_payload = barb_status(None)
    assert invalid_payload["rto_measured_minutes"] is None
    assert invalid_payload["drill_recorded"] is False
    assert invalid_payload["record_invalid"] is True


def test_script_verify_works_with_backend_on_pythonpath(tmp_path: Path) -> None:
    import json
    import os
    import subprocess
    import sys

    good = tmp_path / "good.json"
    good.write_text(json.dumps(build_record(**RAW)), encoding="utf-8")
    script = REPO_ROOT / "scripts" / "barb_failover.py"
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "backend")}
    proc = subprocess.run(
        [sys.executable, str(script), "drill-verify", str(good)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["rto_measured_minutes"] == pytest.approx(30.0)


def test_script_drill_record_refusal_roundtrip_and_unwritable_output(tmp_path: Path) -> None:
    import json
    import subprocess
    import sys

    script = REPO_ROOT / "scripts" / "barb_failover.py"
    out_file = tmp_path / "drill.json"
    base_args = [
        "--authority-host",
        RAW["authority_host"],
        "--standby-host",
        RAW["standby_host"],
        "--authority-down-at",
        RAW["authority_down_at"],
        "--standby-accepting-at",
        RAW["standby_accepting_at"],
        "--last-committed-at-before-down",
        RAW["last_committed_at_before_down"],
        "--operator",
        RAW["operator"],
    ]

    refused = subprocess.run(
        [sys.executable, str(script), "drill-record", "--output", str(out_file), *base_args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert refused.returncode == 1
    assert "error" in json.loads(refused.stdout)
    assert not out_file.exists()

    recorded = subprocess.run(
        [sys.executable, str(script), "drill-record", "--output", str(out_file), *base_args, "--dieter-go-ahead"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert recorded.returncode == 0, recorded.stderr
    rec_doc = json.loads(recorded.stdout)
    assert rec_doc["rto_measured_minutes"] == pytest.approx(30.0)
    assert rec_doc["rpo_measured_minutes"] == pytest.approx(15.0)

    verified = subprocess.run(
        [sys.executable, str(script), "drill-verify", str(out_file)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr
    assert json.loads(verified.stdout)["rto_measured_minutes"] == pytest.approx(30.0)

    unwritable = subprocess.run(
        [sys.executable, str(script), "drill-record", "--output", str(tmp_path), *base_args, "--dieter-go-ahead"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert unwritable.returncode == 2
    assert "error" in json.loads(unwritable.stdout)


def test_rpo_scope_reports_measured_only_from_verified_record(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    import json

    from staff import barb_runtime

    monkeypatch.delenv("BARB_FAILOVER_RECORD", raising=False)
    assert barb_runtime.rpo_scope()["rto_measured_minutes"] is None

    good = tmp_path / "good.json"
    good.write_text(json.dumps(build_record(**RAW)), encoding="utf-8")
    monkeypatch.setenv("BARB_FAILOVER_RECORD", str(good))
    scope = barb_runtime.rpo_scope()
    assert scope["rto_measured_minutes"] == pytest.approx(30.0)
    assert scope["rpo_measured_minutes"] == pytest.approx(15.0)

    forged = build_record(**RAW)
    forged["rto_measured_minutes"] = 0.01
    bad = tmp_path / "forged.json"
    bad.write_text(json.dumps(forged), encoding="utf-8")
    monkeypatch.setenv("BARB_FAILOVER_RECORD", str(bad))
    scope = barb_runtime.rpo_scope()
    assert scope["rto_measured_minutes"] is None
    assert scope.get("record_invalid") is True


def test_copy_of_record_is_independent() -> None:
    record = build_record(**RAW)
    clone = copy.deepcopy(record)
    clone["rto_measured_minutes"] = 999.0
    assert verify_record(record)["rto_measured_minutes"] == pytest.approx(30.0)


@pytest.mark.parametrize("kind", ["huge_int", "deep_nesting", "lone_surrogate_host"])
def test_malformed_json_routes_fail_closed_http_200(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from identity import Principal, require_scope
    from routers.barb import router as barb_router
    from routers.staff_barb import router as staff_barb_router

    from staff import barb_runtime

    path = tmp_path / f"{kind}.json"
    if kind == "huge_int":
        bad = build_record(**RAW)
        bad["rto_measured_minutes"] = 10**400
        path.write_text(json.dumps(bad), encoding="utf-8")
    elif kind == "lone_surrogate_host":
        bad = build_record(**RAW)
        bad["authority_host"] = "\ud800barb"
        path.write_text(json.dumps(bad), encoding="utf-8")
    else:
        path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")

    monkeypatch.setenv("BARB_FAILOVER_RECORD", str(path))
    monkeypatch.delenv("BARB_AUTHORITY_NODE", raising=False)
    monkeypatch.delenv("BARB_AUTHORITY_URL", raising=False)
    monkeypatch.delenv("BARB_AUTHORITY_EPOCH", raising=False)
    barb_runtime.reset_authority_config()

    principal = Principal(id="u", type="human", name="U", roles=["admin"], scopes=["staff.read"])
    app = FastAPI()
    app.include_router(barb_router)
    app.include_router(staff_barb_router, prefix="/api/v1/staff")
    app.dependency_overrides[require_scope("staff.read")] = lambda: principal
    client = TestClient(app)

    for route in ("/barb/status", "/api/barb/status"):
        resp = client.get(route)
        assert resp.status_code == 200, route
        data = resp.json()
        assert data["rto_measured_minutes"] is None
        assert data["rpo_measured_minutes"] is None
        assert data["drill_recorded"] is False
        assert data["record_invalid"] is True

    staff_resp = client.get("/api/v1/staff/barb/status")
    assert staff_resp.status_code == 200
    scope = staff_resp.json()["rpo_scope"]
    assert scope["rto_measured_minutes"] is None
    assert scope["rpo_measured_minutes"] is None
    assert scope["drill_recorded"] is False
    assert scope["record_invalid"] is True


@pytest.mark.parametrize("kind", ["huge_int", "deep_nesting", "lone_surrogate_host"])
def test_script_drill_verify_malformed_json_single_json_no_traceback(
    kind: str,
    tmp_path: Path,
) -> None:
    import json
    import subprocess
    import sys

    path = tmp_path / f"{kind}.json"
    if kind == "huge_int":
        bad = build_record(**RAW)
        bad["rto_measured_minutes"] = 10**400
        path.write_text(json.dumps(bad), encoding="utf-8")
    elif kind == "lone_surrogate_host":
        bad = build_record(**RAW)
        bad["authority_host"] = "\ud800barb"
        path.write_text(json.dumps(bad), encoding="utf-8")
    else:
        path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")

    script = REPO_ROOT / "scripts" / "barb_failover.py"
    proc = subprocess.run(
        [sys.executable, str(script), "drill-verify", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 2, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "Traceback" not in proc.stderr
    assert "Traceback" not in proc.stdout
    doc = json.loads(proc.stdout)
    assert isinstance(doc, dict)
    assert "error" in doc and doc["error"]


@pytest.mark.parametrize(
    ("authority", "standby"),
    [("hub-a", "HUB-A"), ("hub-a", "hub-a."), ("hub-a", "ｈｕｂ-ａ")],
)
def test_canonical_host_variants_rejected(authority: str, standby: str) -> None:
    record = build_record(**RAW)
    record.update(authority_host=authority, standby_host=standby)
    with pytest.raises(BarbFailoverRecordError):
        verify_record(record)


@pytest.mark.parametrize("operator", ["dieter\nFORGED", "dieter\x00x", "dieter\x7f", "dieter\x85"])
def test_operator_control_chars_rejected(operator: str) -> None:
    record = build_record(**RAW)
    record["operator"] = operator
    with pytest.raises(BarbFailoverRecordError):
        verify_record(record)


def test_unknown_extra_keys_rejected() -> None:
    record = build_record(**RAW)
    record["extra_note"] = "hi"
    with pytest.raises(BarbFailoverRecordError):
        verify_record(record)


@pytest.mark.parametrize(
    "raw_extra",
    [', "extra_nan": NaN}', ', "extra_inf": Infinity}', ', "extra_surrogate": "\\ud800"}'],
)
def test_extra_field_nan_inf_surrogate_fail_closed(tmp_path: Path, raw_extra: str) -> None:
    import json

    from barb_failover import load_record_file

    base = json.dumps(build_record(**RAW), allow_nan=False)
    corrupt = tmp_path / "extra.json"
    corrupt.write_bytes((base[:-1] + raw_extra).encode("utf-8"))
    with pytest.raises(ValueError):
        load_record_file(str(corrupt))


def test_oversized_record_file_rejected(tmp_path: Path) -> None:
    from barb_failover import load_record_file

    oversized = tmp_path / "huge.json"
    oversized.write_bytes(b" " * (128 * 1024) + b"{}")
    with pytest.raises(BarbFailoverRecordError):
        load_record_file(str(oversized))


def test_drill_record_refuses_clobber_without_force(tmp_path: Path) -> None:
    import json
    import subprocess
    import sys

    script = REPO_ROOT / "scripts" / "barb_failover.py"
    out = tmp_path / "drill.json"
    sentinel = '{"sentinel": "keep-intact"}\n'
    out.write_text(sentinel, encoding="utf-8")
    args = [
        sys.executable,
        str(script),
        "drill-record",
        "--output",
        str(out),
        "--authority-host",
        RAW["authority_host"],
        "--standby-host",
        RAW["standby_host"],
        "--authority-down-at",
        RAW["authority_down_at"],
        "--standby-accepting-at",
        RAW["standby_accepting_at"],
        "--last-committed-at-before-down",
        RAW["last_committed_at_before_down"],
        "--operator",
        RAW["operator"],
        "--dieter-go-ahead",
    ]
    refused = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
    assert refused.returncode != 0
    assert out.read_text(encoding="utf-8") == sentinel
    forced = subprocess.run([*args, "--force"], capture_output=True, text=True, timeout=60, check=False)
    assert forced.returncode == 0, forced.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["authority_host"] == RAW["authority_host"]
    assert not list(tmp_path.glob("*.tmp"))
