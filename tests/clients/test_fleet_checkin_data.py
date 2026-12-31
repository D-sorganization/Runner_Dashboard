"""Offline spool data helpers. No client, session, or transport is needed."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import fleet_checkin
import pytest
from fleet_validators import FleetArgumentError

pytestmark = pytest.mark.unit


def test_spool_path_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit, override, config, xdg = (tmp_path / name for name in ("explicit", "override", "config", "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("FLEET_CHECKIN_SPOOL", f" {override} ")
    monkeypatch.setenv("RUNNER_DASHBOARD_CONFIG_DIR", f" {config} ")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    assert fleet_checkin.default_spool_path(explicit) == explicit
    assert fleet_checkin.default_spool_path() == override
    monkeypatch.delenv("FLEET_CHECKIN_SPOOL")
    assert fleet_checkin.default_spool_path() == config / "checkin-spool.json"
    monkeypatch.delenv("RUNNER_DASHBOARD_CONFIG_DIR")
    assert fleet_checkin.default_spool_path() == xdg / "runner-dashboard" / "checkin-spool.json"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert fleet_checkin.default_spool_path() == tmp_path / ".config" / "runner-dashboard" / "checkin-spool.json"


@pytest.mark.parametrize(("sequences", "queue"), [([], []), ({}, {})], ids=["sequences-is-list", "queue-is-map"])
def test_spool_rejects_wrong_container_types(tmp_path: Path, sequences: object, queue: object) -> None:
    path = tmp_path / "spool.json"
    path.write_text(json.dumps({"schema_version": 1, "sequences": sequences, "queue": queue}), encoding="utf-8")

    with pytest.raises(FleetArgumentError, match="malformed checkin spool structure"):
        fleet_checkin._load_spool(path)


def test_spool_reports_invalid_json_with_its_path(tmp_path: Path) -> None:
    path = tmp_path / "spool.json"
    path.write_text("{", encoding="utf-8")

    with pytest.raises(FleetArgumentError, match="corrupt checkin spool file") as caught:
        fleet_checkin._load_spool(path)
    assert str(path) in str(caught.value)
    assert isinstance(caught.value.__cause__, json.JSONDecodeError)


def test_spool_preserves_read_error() -> None:
    path = Mock(spec=Path)
    path.exists.return_value = True
    error = OSError("fixture read failure")
    path.read_text.side_effect = error

    with pytest.raises(FleetArgumentError, match="corrupt checkin spool file") as caught:
        fleet_checkin._load_spool(path)
    assert caught.value.__cause__ is error


def test_byte_limit_keeps_newest_in_spool_and_oldest_in_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    queue = [{"n": 1}, {"n": 2}, {"n": 3}]
    # Exactly two compact JSON entries fit, including delimiters.
    limit = len(b'[{"n":1},{"n":2}]')
    monkeypatch.setattr(fleet_checkin, "CHECKIN_BATCH_BYTES", limit)
    assert fleet_checkin._next_batch(queue) == [{"n": 1}, {"n": 2}]
    assert fleet_checkin._bound_queue(queue.copy(), max_events=3, max_bytes=limit) == ([{"n": 2}, {"n": 3}], 1)

    monkeypatch.setattr(fleet_checkin, "CHECKIN_BATCH_BYTES", limit - 1)
    assert fleet_checkin._next_batch(queue) == [{"n": 1}]
    assert fleet_checkin._bound_queue(queue.copy(), max_events=3, max_bytes=limit - 1) == ([{"n": 3}], 2)


def test_batch_count_limit_leaves_source_queue_intact() -> None:
    queue = [{"n": n} for n in range(fleet_checkin.CHECKIN_BATCH_EVENTS + 1)]
    original = queue.copy()
    assert fleet_checkin._next_batch(queue) == original[:-1]
    assert queue == original
