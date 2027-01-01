"""Issue #5677: append-only lane ledger (one record per session + quota snapshots)."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from lane_ledger import LaneLedger, QuotaSnapshot, SessionRecord

START = datetime(2027, 1, 1, 18, 0, tzinfo=UTC)
END = START + timedelta(minutes=5)


def session(**overrides: object) -> SessionRecord:
    fields: dict[str, object] = {
        "session_id": "sess-1",
        "provider": "Muse",
        "model": "muse-ember-1.1",
        "effort": "medium",
        "started_at": START,
        "ended_at": END,
        "exit_code": 0,
        "result_line": "STAFF_RESULT: ok",
        "input_tokens": 100,
        "output_tokens": 50,
        "total_tokens": 150,
    }
    fields.update(overrides)
    return SessionRecord(**fields)  # type: ignore[arg-type]


def test_append_session_and_read_back_one_record(tmp_path: Path) -> None:
    ledger = LaneLedger(tmp_path / "lane.jsonl")
    rec = ledger.append_session(session())
    assert rec["session_id"] == "sess-1"
    assert rec["total_tokens"] == 150
    rows = ledger.records()
    assert len(rows) == 1
    assert ledger.sessions()[0].session_id == "sess-1"
    # persisted as append-only JSONL, one line, no prompt field
    lines = (tmp_path / "lane.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "prompt" not in json.loads(lines[0])


def test_duplicate_session_id_rejected(tmp_path: Path) -> None:
    ledger = LaneLedger(tmp_path / "l.jsonl")
    ledger.append_session(session())
    with pytest.raises(ValueError, match="duplicate"):
        ledger.append_session(session(result_line="again"))
    assert len(ledger.sessions()) == 1


def test_quota_snapshots_append_periodically(tmp_path: Path) -> None:
    ledger = LaneLedger(tmp_path / "l.jsonl")
    ledger.append_quota(QuotaSnapshot(provider="Muse", captured_at=START, remaining_fraction=0.8, window_label="5h"))
    ledger.append_quota(
        QuotaSnapshot(
            provider="Muse", captured_at=START + timedelta(hours=1), remaining_fraction=0.6, window_label="5h"
        )
    )
    snaps = ledger.quota_snapshots("Muse")
    assert [s.remaining_fraction for s in snaps] == [0.8, 0.6]
    assert ledger.quota_snapshots("Codex") == ()


@pytest.mark.parametrize(
    "overrides",
    [
        {"session_id": ""},
        {"session_id": "  "},
        {"provider": 3},
        {"model": None},
        {"effort": True},
        {"exit_code": True},
        {"exit_code": 1.5},
        {"exit_code": 2**32},
        {"exit_code": -(2**31) - 1},
        {"input_tokens": True},
        {"input_tokens": -1},
        {"input_tokens": 1.5},
        {"input_tokens": math.nan},
        {"input_tokens": math.inf},
        {"total_tokens": 999},  # mismatch with input+output
        {"result_line": "line1\nline2"},
        {"result_line": "x" * 501},
        {"started_at": "2027-01-01"},
        {"started_at": datetime(2027, 1, 1)},  # naive
        {"ended_at": START - timedelta(seconds=1)},  # before start
    ],
)
def test_session_record_rejects_invalid(overrides: dict) -> None:
    with pytest.raises((TypeError, ValueError)):
        session(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"provider": ""},
        {"remaining_fraction": True},
        {"remaining_fraction": math.nan},
        {"remaining_fraction": math.inf},
        {"remaining_fraction": -0.1},
        {"remaining_fraction": 1.1},
        {"remaining_fraction": "0.5"},
        {"captured_at": datetime(2027, 1, 1)},
    ],
)
def test_quota_snapshot_rejects_invalid(overrides: dict) -> None:
    base: dict[str, object] = {"provider": "Muse", "captured_at": START, "remaining_fraction": 0.5}
    base.update(overrides)
    with pytest.raises((TypeError, ValueError)):
        QuotaSnapshot(**base)  # type: ignore[arg-type]


def test_from_dict_rejects_prompt_and_unknown_keys(tmp_path: Path) -> None:
    payload = session().to_dict()
    payload["prompt"] = "secret prompt text"
    with pytest.raises(ValueError, match="prompt|unknown"):
        SessionRecord.from_dict(payload)  # type: ignore[arg-type]
    payload2 = session().to_dict()
    payload2["bogus"] = 1
    with pytest.raises(ValueError, match="unknown"):
        SessionRecord.from_dict(payload2)  # type: ignore[arg-type]


def test_from_dict_round_trip_and_missing_field() -> None:
    rec = session(input_tokens=None, output_tokens=None, total_tokens=None)
    assert SessionRecord.from_dict(rec.to_dict()) == rec
    bad = rec.to_dict()
    del bad["exit_code"]
    with pytest.raises(ValueError, match="missing"):
        SessionRecord.from_dict(bad)


def test_windows_exit_codes_accepted(tmp_path: Path) -> None:
    ledger = LaneLedger(tmp_path / "l.jsonl")
    ledger.append_session(session(session_id="av", exit_code=3221225477))
    ledger.append_session(session(session_id="ctrlc", exit_code=0xC000013A))
    assert [s.exit_code for s in ledger.sessions()] == [3221225477, 0xC000013A]


def test_truncated_final_line_recovered_on_read_and_append(tmp_path: Path) -> None:
    path = tmp_path / "l.jsonl"
    ledger = LaneLedger(path)
    ledger.append_session(session())
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"kind": "quota_snapshot", "provider": "Cl')
    assert [s.session_id for s in ledger.sessions()] == ["sess-1"]
    ledger.append_quota(QuotaSnapshot(provider="Muse", captured_at=START, remaining_fraction=0.5))
    ledger.append_session(session(session_id="sess-2", exit_code=3221225477))
    assert [s.session_id for s in ledger.sessions()] == ["sess-1", "sess-2"]
    assert [q.remaining_fraction for q in ledger.quota_snapshots("Muse")] == [0.5]


def test_token_usage_absent_when_log_does_not_report_it(tmp_path: Path) -> None:
    ledger = LaneLedger(tmp_path / "l.jsonl")
    ledger.append_session(session(input_tokens=None, output_tokens=None, total_tokens=None))
    stored = ledger.sessions()[0]
    assert stored.total_tokens is None and stored.input_tokens is None
