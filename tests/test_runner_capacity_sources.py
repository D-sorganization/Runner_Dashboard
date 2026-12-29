"""A sibling WSL distro's runner pool must reach ``runner_capacity`` (#5374).

``_build_runner_capacity_snapshot`` samples one ``RUNNER_BASE_DIR`` plus one
scheduler state file, so a second distro's runners (its own systemd, its own
runner installs) are invisible and the host under-reports capacity. The host-side
timer writes that distro's runner state to a shared path; the dashboard merges a
configured snapshot into ``runner_capacity`` and labels the source.

Fail-closed: a missing, unreadable, unwritable or stale snapshot reads unknown,
never healthy, and the merge never overwrites the local distro's own counts.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import runner_capacity_sources as sources  # noqa: E402

_LOCAL = {
    "machine": "ControlTower-Runner",
    "installed_runners": 8,
    "state": {"desired": 2, "online": 2, "busy": 2},
}


def _write_snapshot(
    tmp_path: Path,
    *,
    source: str = "CT-NVMe",
    written_at: datetime | None = None,
    units: tuple[int, ...] = (1, 2, 3, 4),
    busy: tuple[int, ...] = (3,),
    extra_units: tuple[str, ...] = (),
) -> Path:
    stamp = written_at or datetime.now(UTC) - timedelta(minutes=2)
    runners = [{"unit": f"ControlTower-nvme-{n}", "status": "online", "busy": n in busy} for n in units]
    runners.extend({"unit": name, "status": "online", "busy": False} for name in extra_units)
    path = tmp_path / f"{source}.json"
    path.write_text(
        json.dumps(
            {
                "source": source,
                "written_at": stamp.isoformat().replace("+00:00", "Z"),
                "runners": runners,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_sibling_snapshot_merges_with_its_source_label(tmp_path: Path) -> None:
    path = _write_snapshot(tmp_path)

    record = sources.read_extra_runner_source(path)

    assert record["status"] == "ok"
    assert record["source"] == "CT-NVMe"
    assert record["stale"] is False
    assert record["counts"] == {"installed": 4, "online": 4, "busy": 1}
    assert [r["unit"] for r in record["runners"]][0] == "ControlTower-nvme-1"


def test_missing_snapshot_reads_unknown(tmp_path: Path) -> None:
    record = sources.read_extra_runner_source(tmp_path / "absent.json")

    assert record["status"] == "unknown"
    assert record["reason"] == "missing"
    assert record["counts"] == {"installed": None, "online": None, "busy": None}
    assert record["runners"] == []


def test_stale_snapshot_reads_unknown(tmp_path: Path) -> None:
    path = _write_snapshot(tmp_path, written_at=datetime.now(UTC) - timedelta(hours=2))

    record = sources.read_extra_runner_source(path, max_age_s=900.0)

    assert record["status"] == "unknown"
    assert record["reason"] == "stale"
    assert record["stale"] is True
    assert record["counts"] == {"installed": None, "online": None, "busy": None}


def test_snapshot_without_a_write_time_reads_unknown(tmp_path: Path) -> None:
    path = tmp_path / "undated.json"
    path.write_text(json.dumps({"source": "CT-NVMe", "runners": [{"unit": "u-1"}]}), encoding="utf-8")

    record = sources.read_extra_runner_source(path)

    assert record["status"] == "unknown"
    assert record["reason"] == "no-write-time"


def test_invalid_snapshot_reads_unknown(tmp_path: Path) -> None:
    path = tmp_path / "invalid.json"
    path.write_text("not json", encoding="utf-8")

    record = sources.read_extra_runner_source(path)

    assert record["status"] == "unknown"
    assert record["reason"] == "invalid"


def test_duplicate_unit_names_count_once_and_local_units_win(tmp_path: Path) -> None:
    path = _write_snapshot(tmp_path, extra_units=("ControlTower-nvme-5", "runner-1"))

    record = sources.read_extra_runner_source(path)
    merged = sources.attach_extra_runner_sources(dict(_LOCAL), [record], local_units=("runner-1", "runner-2"))

    units = [r["unit"] for r in merged["extra_runner_sources"][0]["runners"]]
    assert "runner-1" not in units
    assert units.count("ControlTower-nvme-5") == 1
    assert merged["extra_runner_sources"][0]["counts"]["installed"] == 5


def test_local_counts_survive_the_merge(tmp_path: Path) -> None:
    record = sources.read_extra_runner_source(_write_snapshot(tmp_path))

    merged = sources.attach_extra_runner_sources(dict(_LOCAL), [record], local_units=())

    assert merged["installed_runners"] == 8
    assert merged["state"] == {"desired": 2, "online": 2, "busy": 2}
    assert merged["combined_runner_counts"] == {
        "local": {"installed": 8, "online": 2, "busy": 2},
        "extra": {"installed": 4, "online": 4, "busy": 1},
        "total": {"installed": 12, "online": 6, "busy": 3},
        "complete": True,
        "unknown_sources": [],
    }


def test_unconfigured_snapshot_leaves_capacity_untouched() -> None:
    assert sources.attach_extra_runner_sources(dict(_LOCAL), [], local_units=()) == _LOCAL


def test_unknown_source_never_inflates_capacity(tmp_path: Path) -> None:
    good = sources.read_extra_runner_source(_write_snapshot(tmp_path))
    missing = sources.read_extra_runner_source(tmp_path / "absent.json")

    merged = sources.attach_extra_runner_sources(dict(_LOCAL), [good, missing], local_units=())

    combined = merged["combined_runner_counts"]
    assert [s["source"] for s in merged["extra_runner_sources"]] == ["CT-NVMe", "absent"]
    assert combined["local"] == {"installed": 8, "online": 2, "busy": 2}
    assert combined["extra"] == {"installed": 4, "online": 4, "busy": 1}
    assert combined["total"] == {"installed": 12, "online": 6, "busy": 3}
    assert combined["complete"] is False
    assert combined["unknown_sources"] == ["absent"]


def test_extra_snapshot_paths_split_configured_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNNER_EXTRA_SNAPSHOT", " /mnt/f/a.json , /mnt/f/b.json ")

    assert sources.extra_snapshot_paths() == (Path("/mnt/f/a.json"), Path("/mnt/f/b.json"))


@pytest.mark.parametrize("bad_runners", ["corrupt", None, {}])
def test_read_extra_runner_source_rejects_non_list_runners(tmp_path: Path, bad_runners: object) -> None:
    snap = tmp_path / "bad.json"
    written = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    payload: dict[str, object] = {"source": "S", "written_at": written}
    if bad_runners is not None:
        payload["runners"] = bad_runners
    snap.write_text(json.dumps(payload), encoding="utf-8")
    rec = sources.read_extra_runner_source(snap)
    assert rec["status"] == "unknown"
    assert rec["counts"] == {"installed": None, "online": None, "busy": None}


def test_read_extra_runner_source_rejects_non_finite_and_invalid_max_age(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    snap = _write_snapshot(tmp_path)
    with pytest.raises(ValueError, match="max_age_s"):
        sources.read_extra_runner_source(snap, max_age_s=float("nan"))
    for bad_env in ("nan", "inf", "", "not-a-number"):
        monkeypatch.setenv("RUNNER_EXTRA_SNAPSHOT_MAX_AGE_S", bad_env)
        assert sources._max_age_s() == sources.DEFAULT_EXTRA_SNAPSHOT_MAX_AGE_S


def test_blank_max_age_env_still_reads_a_configured_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RUNNER_EXTRA_SNAPSHOT", str(_write_snapshot(tmp_path)))
    monkeypatch.setenv("RUNNER_EXTRA_SNAPSHOT_MAX_AGE_S", "")

    records = sources.collect_extra_runner_sources()

    assert [record["status"] for record in records] == ["ok"]
    assert records[0]["stale"] is False


def test_build_runner_capacity_snapshot_attaches_configured_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import server

    base = tmp_path / "actions-runners"
    (base / "runner-1").mkdir(parents=True)
    sibling = _write_snapshot(tmp_path, units=(1, 2, 3, 4), busy=())
    monkeypatch.setattr(server, "RUNNER_BASE_DIR", base)
    monkeypatch.setattr(server, "_load_runner_schedule_config", lambda: {"default_count": 1, "max_count": 8})
    monkeypatch.setattr(server, "_sync_runner_scheduler_state", lambda config: {"desired": 1, "online": 1, "busy": 0})
    monkeypatch.setattr(server, "_unit_active_sync", lambda unit: True)
    monkeypatch.setattr(server, "_runner_limit", lambda: 8)
    monkeypatch.setattr(server.runner_host_capacity, "host_runner_hard_cap", lambda *_a, **_k: 8)
    monkeypatch.setattr(server.runner_host_capacity, "schedule_config_drift", lambda *_a, **_k: [])
    monkeypatch.setenv("RUNNER_EXTRA_SNAPSHOT", str(sibling))

    snapshot = server._build_runner_capacity_snapshot()

    assert snapshot["installed_runners"] == 1
    assert [s["source"] for s in snapshot["extra_runner_sources"]] == ["CT-NVMe"]
    assert snapshot["combined_runner_counts"]["total"] == {"installed": 5, "online": 5, "busy": 0}


def test_non_utf8_snapshot_reads_unknown_instead_of_crashing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    snap = tmp_path / "utf16.json"
    written = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    payload = {"source": "CT-NVMe", "written_at": written, "runners": [{"unit": "u-1", "status": "online"}]}
    snap.write_bytes(json.dumps(payload).encode("utf-16"))

    record = sources.read_extra_runner_source(snap)

    assert record["status"] == "unknown"
    assert record["reason"] == "invalid"
    assert record["counts"] == {"installed": None, "online": None, "busy": None}
    assert record["runners"] == []

    monkeypatch.setenv("RUNNER_EXTRA_SNAPSHOT", str(snap))
    collected = sources.collect_extra_runner_sources()
    assert [item["status"] for item in collected] == ["unknown"]
    assert [item["reason"] for item in collected] == ["invalid"]
