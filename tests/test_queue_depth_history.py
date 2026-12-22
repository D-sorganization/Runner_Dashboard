"""Merge-queue depth sampling over time (#5219): stored snapshots, and gaps that stay gaps."""

from __future__ import annotations

import asyncio
import importlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import coordination.overload as overload_mod
import gh_client
import pytest

REPO = "D-sorganization/Runner_Dashboard"
OTHER = "D-sorganization/Tools"
T0 = datetime(2026, 12, 22, 1, 0, tzinfo=UTC)


@pytest.fixture
def history() -> Any:
    return importlib.import_module("coordination.queue_depth_history")


@pytest.fixture
def store(history: Any, tmp_path: Path) -> Any:
    return history.QueueDepthHistory(tmp_path / "depth.sqlite3")


def _paginate(count: int, *, failing: str | None = None):
    async def _gen(path: str):
        if failing and failing in path:
            raise RuntimeError("boom")
        for i in range(count):
            yield {"id": i}

    return _gen


async def test_periodic_samples_are_stored_with_timestamps(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for tick, depth in enumerate((3, 0)):
        monkeypatch.setattr(gh_client, "paginate", _paginate(depth))
        await overload_mod.sample_merge_queue_depth([REPO], store, now=T0 + timedelta(minutes=5 * tick))

    points = store.since(REPO, T0)
    assert [(p.sampled_at, p.depth) for p in points] == [(T0, 3), (T0 + timedelta(minutes=5), 0)]


async def test_failed_fetch_leaves_a_gap_not_a_zero(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for tick, failing in enumerate((None, "Runner_Dashboard", None)):
        monkeypatch.setattr(gh_client, "paginate", _paginate(2, failing=failing))
        warnings = await overload_mod.sample_merge_queue_depth(
            [REPO, OTHER], store, now=T0 + timedelta(minutes=5 * tick)
        )
        assert bool(warnings) is (failing is not None)

    assert [p.sampled_at for p in store.since(REPO, T0)] == [T0, T0 + timedelta(minutes=10)]
    assert len(store.since(OTHER, T0)) == 3  # one repo's failure does not cost another its sample


async def test_capped_scan_is_marked_as_a_lower_bound(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(overload_mod, "_MAX_QUEUE_RUNS_SCANNED", 2)
    monkeypatch.setattr(gh_client, "paginate", _paginate(5))
    await overload_mod.sample_merge_queue_depth([REPO], store, now=T0)
    assert [(p.depth, p.capped) for p in store.since(REPO, T0)] == [(2, True)]


def test_history_survives_reopen_and_prunes_old_samples(history: Any, tmp_path: Path) -> None:
    path = tmp_path / "depth.sqlite3"
    history.QueueDepthHistory(path).record(REPO, 1, sampled_at=T0)
    late = T0 + history.RETENTION + timedelta(minutes=1)
    reopened = history.QueueDepthHistory(path)
    assert [p.depth for p in reopened.since(REPO, T0)] == [1]
    reopened.record(REPO, 7, sampled_at=late)
    assert [p.depth for p in reopened.since(REPO, T0)] == [7]


def test_record_rejects_bad_samples(store: Any) -> None:
    with pytest.raises(ValueError, match="depth"):
        store.record(REPO, -1, sampled_at=T0)
    with pytest.raises(ValueError, match="timezone"):
        store.record(REPO, 1, sampled_at=T0.replace(tzinfo=None))
    with pytest.raises(ValueError):
        store.record("no-slash", 1, sampled_at=T0)


async def test_loop_keeps_sampling_after_a_failed_tick(monkeypatch: pytest.MonkeyPatch, store: Any) -> None:
    ticks = 0
    recovered = asyncio.Event()

    async def _sample(_repos: Any, _store: Any) -> list[str]:
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            raise OSError("disk full")
        recovered.set()
        return []

    monkeypatch.setattr(overload_mod, "sample_merge_queue_depth", _sample)
    task = asyncio.create_task(overload_mod.merge_queue_depth_loop([REPO], lambda: store, interval=0.001))
    try:
        await asyncio.wait_for(recovered.wait(), timeout=5)
    finally:
        task.cancel()
