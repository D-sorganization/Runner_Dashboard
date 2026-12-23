"""Shared lease table claim semantics (Panel th_70cbb5fe6df8, issue #5278).

One shared table replaces per-host lease files: exactly one live holder per
PR lane, an expired lease can be reclaimed, and only the holder can release.
"""

from __future__ import annotations

import multiprocessing as mp
import sqlite3
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in ("backend", "scripts"):
    if str(_REPO_ROOT / _sub) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT / _sub))

from coordination.shared_lease_table import SharedLeaseTable  # noqa: E402

_RACE_KEY = "D-sorganization/Repo#5278"
_RACE_HOLDERS = 8
_RACE_ROUNDS = 3


def _race_for_one_claim(db_path: str, holder: str, start: object, results: object, moment: float) -> None:
    """Take the same lane in a separate process once every process is released."""
    table = SharedLeaseTable(db_path)
    start.wait(timeout=60)  # type: ignore[attr-defined]
    outcome: object
    try:
        outcome = table.claim(_RACE_KEY, holder, ttl_seconds=60, now=moment)
    except Exception as exc:  # noqa: BLE001 - a lock-mode defect must surface as a failed assert
        outcome = f"error:{type(exc).__name__}: {exc}"
    results.put((holder, outcome))  # type: ignore[attr-defined]


@pytest.fixture()
def table(tmp_path: Path) -> SharedLeaseTable:
    return SharedLeaseTable(tmp_path / "leases.db")


def test_second_live_claim_is_refused(table: SharedLeaseTable) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)
    assert not table.claim("Repo#1", "host-b", ttl_seconds=60, now=1010.0)
    assert table.holder("Repo#1", now=1010.0) == "host-a"


def test_expired_lease_can_be_reclaimed(table: SharedLeaseTable) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)
    assert table.claim("Repo#1", "host-b", ttl_seconds=60, now=1061.0)
    assert table.holder("Repo#1", now=1061.0) == "host-b"


def test_only_holder_can_release(table: SharedLeaseTable) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)
    assert not table.release("Repo#1", "host-b", now=1010.0)
    assert table.holder("Repo#1", now=1010.0) == "host-a"
    assert table.release("Repo#1", "host-a", now=1010.0)
    assert table.holder("Repo#1", now=1010.0) is None


def test_distinct_prs_do_not_collide(table: SharedLeaseTable) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)
    assert table.claim("Repo#2", "host-b", ttl_seconds=60, now=1000.0)


@pytest.mark.requires_posix
@pytest.mark.skipif("fork" not in mp.get_all_start_methods(), reason="a real process race needs fork")
def test_processes_racing_for_one_lane_produce_exactly_one_winner(table: SharedLeaseTable, tmp_path: Path) -> None:
    """The headline atomicity claim, measured: N processes, one lane, one winner.

    ``claim`` documents ``BEGIN IMMEDIATE`` (a write lock taken *before* the
    read). Drop it and every other test still passes while several processes
    read a free lane and all write, so the guarantee is only real if this test
    sees the race.
    """
    db_path = str(tmp_path / "leases.db")
    table.claim("Repo#warmup", "host-warmup", ttl_seconds=60, now=1000.0)

    context = mp.get_context("fork")
    for round_index in range(_RACE_ROUNDS):
        moment = 2000.0 + round_index * 1000.0
        start = context.Barrier(_RACE_HOLDERS)
        results = context.Queue()
        holders = [f"host-{index}" for index in range(_RACE_HOLDERS)]
        workers = [
            context.Process(
                target=_race_for_one_claim,
                args=(db_path, holder, start, results, moment),
            )
            for holder in holders
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=120)
        assert not any(worker.is_alive() for worker in workers), "claim worker hung"

        outcomes = [results.get(timeout=30) for _ in holders]
        winners = sorted(holder for holder, won in outcomes if won is True)
        errors = [outcome for _, outcome in outcomes if isinstance(outcome, str)]
        assert not errors, f"claim raised under race: {errors}"
        assert len(winners) == 1, (
            f"round {round_index}: {len(winners)} of {_RACE_HOLDERS} processes won one lane "
            f"({winners}) - the claim is not atomic"
        )
        assert table.holder(_RACE_KEY, now=moment) == winners[0]


@pytest.mark.parametrize("bad_ttl", [0.0, -5.0, True, float("nan"), float("inf"), None, "not-a-number"])
def test_claim_refuses_a_ttl_that_cannot_hold_a_lane(table: SharedLeaseTable, tmp_path: Path, bad_ttl: object) -> None:
    """A rejected claim must not report a win and must not leave a dead row."""
    with pytest.raises(ValueError):
        table.claim("Repo#1", "host-a", ttl_seconds=bad_ttl, now=1000.0)  # type: ignore[arg-type]

    assert table.holder("Repo#1", now=1000.0) is None
    with sqlite3.connect(tmp_path / "leases.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM lane_leases").fetchone()[0] == 0


def test_a_refused_ttl_leaves_the_live_holder_untouched(table: SharedLeaseTable, tmp_path: Path) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)

    with pytest.raises(ValueError):
        table.claim("Repo#1", "host-b", ttl_seconds=0.0, now=1010.0)

    assert table.holder("Repo#1", now=1010.0) == "host-a"
    with sqlite3.connect(tmp_path / "leases.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM lane_leases").fetchone()[0] == 1
