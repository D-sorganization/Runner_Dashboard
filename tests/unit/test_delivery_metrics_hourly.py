"""Fleet-wide default-on delivery metrics with cached hourly buckets (#5218)."""

from __future__ import annotations

import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from coordination import board
from delivery_metrics import config
from delivery_metrics.db import init_db
from delivery_metrics.models import CheckRunSnapshot, PrSnapshot
from delivery_metrics.parse import parse_pull_list_item
from delivery_metrics.report import build_metrics_report
from delivery_metrics.sync import collect_delivery_metrics_once
from gh_client import GhNotFound

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
HOUR = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
REPO_A = "D-sorganization/Alpha"
REPO_B = "D-sorganization/Beta"


def _listed_pull(repo: str, number: int, *, merged_at: datetime | None, cycle: timedelta) -> PrSnapshot:
    """A pull as the list endpoint returns it: ``merged_at`` but no ``merged`` key."""
    end = merged_at or HOUR
    return parse_pull_list_item(
        repo,
        {
            "number": number,
            "state": "closed",
            "head": {"sha": f"{repo}-{number}"},
            "created_at": (end - cycle).isoformat(),
            "updated_at": end.isoformat(),
            "closed_at": end.isoformat(),
            "merged_at": merged_at.isoformat() if merged_at else None,
        },
    )


class _Collector:
    def __init__(self, pulls: dict[str, tuple[PrSnapshot, ...]]) -> None:
        self._pulls = pulls
        self.check_calls = 0

    async def list_pulls_updated_since(
        self, repo_full: str, since: datetime, *, max_pages: int = 3
    ) -> tuple[PrSnapshot, ...]:
        if repo_full not in self._pulls:
            raise GhNotFound(repo_full)
        return self._pulls[repo_full]

    async def fetch_pull(self, repo_full: str, number: int) -> PrSnapshot:
        raise AssertionError("sync must not fetch pulls one by one")

    async def list_check_runs(self, repo_full: str, head_sha: str) -> tuple[CheckRunSnapshot, ...]:
        self.check_calls += 1
        return ()


def _fleet() -> _Collector:
    return _Collector(
        {
            REPO_A: (
                _listed_pull(REPO_A, 1, merged_at=HOUR + timedelta(minutes=5), cycle=timedelta(hours=1)),
                _listed_pull(REPO_A, 2, merged_at=HOUR + timedelta(minutes=50), cycle=timedelta(hours=3)),
                _listed_pull(REPO_A, 3, merged_at=None, cycle=timedelta(hours=9)),
            ),
            REPO_B: (_listed_pull(REPO_B, 1, merged_at=HOUR + timedelta(minutes=59), cycle=timedelta(hours=10)),),
        }
    )


def _report(db: Path, repo_full: str | None = None) -> dict:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return build_metrics_report(conn, since=NOW - timedelta(days=1), until=NOW, repo_full=repo_full, now=NOW)
    finally:
        conn.close()


def test_enabled_by_default_with_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHBOARD_ENABLE_DELIVERY_METRICS", raising=False)
    assert config.delivery_metrics_enabled() is True
    monkeypatch.setenv("DASHBOARD_ENABLE_DELIVERY_METRICS", "false")
    assert config.delivery_metrics_enabled() is False


def test_default_repos_are_the_active_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DELIVERY_METRICS_REPOS", raising=False)
    monkeypatch.setattr(board, "fleet_repos", lambda: ["Alpha", "Runner_Dashboard"])
    assert config.delivery_metrics_repos() == [f"{config.ORG}/Alpha", f"{config.ORG}/Runner_Dashboard"]


@pytest.mark.asyncio
async def test_sync_stores_hourly_merges_and_median_cycle_time(tmp_path: Path) -> None:
    db = init_db(tmp_path / "dm.db")
    for _ in range(2):  # a repeated pass must not double-count
        await collect_delivery_metrics_once(_fleet(), [REPO_A, REPO_B], db_path=db, now=NOW)

    hour = "2026-12-20T09:00:00Z"
    fleet = _report(db)
    assert fleet["summary"]["merged"] == 3
    assert fleet["hourly_repos"] == {hour: {REPO_A: 2, REPO_B: 1}}
    assert _report(db, REPO_A)["hourly_repos"] == {hour: {REPO_A: 2}}
    assert fleet["hourly_buckets"] == [{"hour_start": hour, "merges": 3, "median_cycle_seconds": 3 * 3600.0}]
    assert _report(db, REPO_A)["hourly_buckets"] == [
        {"hour_start": hour, "merges": 2, "median_cycle_seconds": 2 * 3600.0}
    ]


@pytest.mark.asyncio
async def test_report_never_shells_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = init_db(tmp_path / "dm.db")
    await collect_delivery_metrics_once(_fleet(), [REPO_A], db_path=db, now=NOW)

    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("page paint must not start a process")

    monkeypatch.setattr(subprocess, "Popen", _refuse)
    assert _report(db)["hourly_buckets"][0]["merges"] == 2


@pytest.mark.asyncio
async def test_one_unreadable_repo_does_not_stop_the_fleet(tmp_path: Path) -> None:
    db = init_db(tmp_path / "dm.db")
    await collect_delivery_metrics_once(_fleet(), ["D-sorganization/Gone", REPO_B], db_path=db, now=NOW)
    assert _report(db)["hourly_buckets"][0]["merges"] == 1


@pytest.mark.asyncio
async def test_backfill_bounds_check_run_requests(tmp_path: Path) -> None:
    pulls = tuple(_listed_pull(REPO_A, n, merged_at=HOUR, cycle=timedelta(hours=1)) for n in range(1, 101))
    collector = _Collector({REPO_A: pulls})
    db = init_db(tmp_path / "dm.db")
    await collect_delivery_metrics_once(collector, [REPO_A], db_path=db, now=NOW)
    assert collector.check_calls <= 25
    assert _report(db)["hourly_buckets"][0]["merges"] == 100
