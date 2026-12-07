"""Lane-file cap: a pool rejects a lane once the cap is full (#4279, K-19)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pool_controller.lane_cap import (
    LaneCapError,
    LaneFileCapConfig,
    LanePool,
    PoolCapExceeded,
    load_lane_file_cap,
)
from pool_controller.lane_file import read_lane_file, write_lane_file
from pool_controller.lane_state import LaneState


def test_pool_rejects_first_lane_when_cap_is_zero(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    pool = LanePool(log_dir, LaneFileCapConfig(max_lanes=0))

    with pytest.raises(PoolCapExceeded, match="cap"):
        pool.admit(session="lane-a", role="lane")

    created = list(log_dir.glob("*.lane.json")) if log_dir.is_dir() else []
    assert created == []


def test_pool_rejects_lane_past_its_cap(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    pool = LanePool(log_dir, LaneFileCapConfig(max_lanes=1))

    admitted = pool.admit(session="lane-a", role="lane")

    assert admitted.name == "lane-a.lane.json"
    assert read_lane_file(admitted)["state"] == LaneState.PENDING.value
    with pytest.raises(PoolCapExceeded, match="cap"):
        pool.admit(session="lane-b", role="lane")
    assert not (log_dir / "lane-b.lane.json").exists()
    assert pool.live_count() == 1


def test_pool_admits_lanes_under_cap(tmp_path: Path) -> None:
    pool = LanePool(tmp_path / "logs", LaneFileCapConfig.from_mapping({"max_lanes": 2, "dry_run": True}))

    pool.admit(session="lane-a", role="lane")
    second = pool.admit(session="lane-b", role="lane")

    assert second.is_file()
    assert pool.live_count() == 2


def test_terminal_lane_does_not_consume_the_cap(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    write_lane_file(log_dir, "done", "lane", LaneState.EXITED)
    pool = LanePool(log_dir, LaneFileCapConfig(max_lanes=1))

    admitted = pool.admit(session="lane-a", role="lane")

    assert admitted.is_file()
    assert pool.live_count() == 1


def test_readmit_of_live_lane_does_not_pass_the_cap(tmp_path: Path) -> None:
    pool = LanePool(tmp_path / "logs", LaneFileCapConfig(max_lanes=1))

    first = pool.admit(session="lane-a", role="lane")
    again = pool.admit(session="lane-a", role="lane")

    assert again == first
    assert pool.live_count() == 1


def test_lane_file_cap_rejects_negative_and_bool() -> None:
    with pytest.raises(LaneCapError, match="max_lanes"):
        LaneFileCapConfig(max_lanes=-1)
    with pytest.raises(LaneCapError, match="max_lanes"):
        LaneFileCapConfig(max_lanes=True)  # type: ignore[arg-type]


def test_lane_file_cap_mapping_requires_max_lanes() -> None:
    with pytest.raises(LaneCapError, match="max_lanes"):
        LaneFileCapConfig.from_mapping({})


def test_load_lane_file_cap_reads_max_lanes(tmp_path: Path) -> None:
    path = tmp_path / "pool-cap.json"
    path.write_text('{"max_lanes": 4}\n', encoding="utf-8")

    cap = load_lane_file_cap(path)

    assert cap.max_lanes == 4


def test_admit_rejects_unsafe_session(tmp_path: Path) -> None:
    pool = LanePool(tmp_path / "logs", LaneFileCapConfig(max_lanes=1))

    with pytest.raises(LaneCapError, match="session"):
        pool.admit(session="../escape", role="lane")
    with pytest.raises(LaneCapError, match="session"):
        pool.admit(session="", role="lane")
