"""Run ID reuse across work-lease epochs must fail the lineage audit (#5550)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from lane_exit import LaneExitConfig, LaneExitService, LeaseConflictError

KEY = ("Runner_Dashboard", "issue", 5550)


def _svc(tmp_path: Path) -> tuple[LaneExitService, list[float]]:
    now = [1_700_000_000.0]
    cfg = LaneExitConfig("tok", "http://127.0.0.1:9/openbot", "sec", True, False, 0.0)
    return LaneExitService(tmp_path / "le.sqlite3", config=cfg, clock=lambda: now[0], sender=lambda *_a: 202), now


def _claim(svc: LaneExitService, run_id: str, **kw: object) -> dict[str, object]:
    body: dict[str, object] = {
        "repo": KEY[0],
        "item_type": KEY[1],
        "item_number": KEY[2],
        "holder": "cursor",
        "lane_id": "lane-a",
        "run_id": run_id,
        "ttl_sec": 30,
    }
    body.update(kw)
    return svc.claim(body)


def _forge_mint(svc: LaneExitService, *, epoch: int, run_id: str, holder: str = "cursor") -> None:
    """Append a forged accepted mint reusing ``run_id`` and align the live row to it."""
    svc._db.execute(
        "INSERT INTO work_lease_log (repo, item_type, item_number, event, outcome, epoch, prev_epoch, "
        "holder, lane_id, run_id, head_sha, reason, at) VALUES "
        "(?, ?, ?, 'minted', 'accepted', ?, ?, ?, ?, ?, NULL, 'fresh', 1700000000.0)",
        (*KEY, epoch, epoch - 1, holder, "lane-a", run_id),
    )
    svc._db.execute(
        "UPDATE work_leases SET holder=?, lane_id='lane-a', run_id=?, epoch=?, "
        "state='active' WHERE repo=? AND item_type=? AND item_number=?",
        (holder, run_id, epoch, *KEY),
    )


def _release(svc: LaneExitService, rec: dict[str, object]) -> None:
    svc.release(
        {
            "repo": KEY[0],
            "item_type": KEY[1],
            "item_number": KEY[2],
            "holder": str(rec["holder"]),
            "lease_token": rec["lease_token"],
        }
    )


def test_adjacent_run_reuse_across_epochs_is_reported(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _release(svc, _claim(svc, "run-reused"))
    assert svc.verify_work_lease_lineage(*KEY) == []
    _forge_mint(svc, epoch=2, run_id="run-reused", holder="claude")
    violations = svc.verify_work_lease_lineage(*KEY)
    assert violations == ["run_id reused epoch=1 epoch=2"]
    assert "run-reused" not in " ".join(violations)


def test_nonadjacent_run_reuse_is_reported(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _release(svc, _claim(svc, "run-reused"))
    _release(svc, _claim(svc, "run-other"))
    assert svc.verify_work_lease_lineage(*KEY) == []
    _forge_mint(svc, epoch=3, run_id="run-reused")
    violations = svc.verify_work_lease_lineage(*KEY)
    assert violations == ["run_id reused epoch=1 epoch=3"]
    assert "run-reused" not in " ".join(violations)


def test_run_reused_from_migrated_baseline_is_reported(tmp_path: Path) -> None:
    db = tmp_path / "le.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE work_leases (repo TEXT NOT NULL, item_type TEXT NOT NULL, item_number INTEGER NOT NULL,"
        " holder TEXT NOT NULL, lane_id TEXT NOT NULL, run_id TEXT NOT NULL, ttl_sec INTEGER NOT NULL,"
        " expires_at REAL NOT NULL, claimed_at REAL NOT NULL, PRIMARY KEY (repo, item_type, item_number))"
    )
    conn.execute(
        "INSERT INTO work_leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (KEY[0], KEY[1], KEY[2], "cursor", "lane-a", "run-baseline", 30, 1700000030.0, 1700000000.0),
    )
    conn.commit()
    conn.close()
    svc, now = _svc(tmp_path)
    assert svc.verify_work_lease_lineage(*KEY) == []
    now[0] += 31
    _claim(svc, "run-new")
    for table in ("work_lease_log", "work_leases"):
        svc._db.execute(f"UPDATE {table} SET run_id='run-baseline' WHERE epoch=2")
    violations = svc.verify_work_lease_lineage(*KEY)
    assert violations == ["run_id reused epoch=1 epoch=2"]
    assert "run-baseline" not in " ".join(violations)


def test_valid_renewals_and_rejected_reuse_stay_clean(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    rec = _claim(svc, "run-1")
    renewed = _claim(svc, "run-1", lease_token=rec["lease_token"])
    assert renewed["epoch"] == 1
    _release(svc, renewed)
    # The writer rejects this reuse; a rejected row is not an accepted reuse.
    with pytest.raises(LeaseConflictError, match="lease_expired"):
        _claim(svc, "run-1")
    assert svc.verify_work_lease_lineage(*KEY) == []


def test_same_run_on_independent_keys_stays_clean(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _claim(svc, "run-1")
    _claim(svc, "run-1", item_type="pr", head_sha="a" * 40)
    _claim(svc, "run-1", item_number=5551)
    assert svc.verify_work_lease_lineage(*KEY) == []
    assert svc.verify_work_lease_lineage(KEY[0], "pr", KEY[2]) == []
    assert svc.verify_work_lease_lineage(KEY[0], "issue", 5551) == []


def test_replayed_mints_report_each_reuse_pair_once(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _release(svc, _claim(svc, "sensitive-id"))
    for epoch in (2, 2, 3, 2):
        _forge_mint(svc, epoch=epoch, run_id="sensitive-id")
    violations = svc.verify_work_lease_lineage(*KEY)
    assert [v for v in violations if v.startswith("run_id reused")] == [
        "run_id reused epoch=1 epoch=2",
        "run_id reused epoch=1 epoch=3",
    ]
    assert "invalid mint epoch=2 prev=1" in violations
    assert "sensitive-id" not in " ".join(violations)


@pytest.mark.parametrize("origin", ["baseline", "minted"])
def test_run_comparison_trims_whitespace_and_preserves_writer_case(tmp_path: Path, origin: str) -> None:
    svc, _ = _svc(tmp_path)
    _release(svc, _claim(svc, "Run-A"))
    _release(svc, _claim(svc, "run-a"))
    assert svc.verify_work_lease_lineage(*KEY) == []
    svc._db.execute("UPDATE work_lease_log SET event=? WHERE event='minted' AND epoch=1", (origin,))
    _forge_mint(svc, epoch=3, run_id="  Run-A\t")
    assert "run_id reused epoch=1 epoch=3" in svc.verify_work_lease_lineage(*KEY)


@pytest.mark.parametrize("origin", ["baseline", "minted"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", True),
        ("run_id", b"hidden"),
        ("run_id", "  "),
        ("run_id", "x" * 129),
        ("run_id", " " + "x" * 128),
        ("epoch", True),
        ("epoch", 1.5),
        ("epoch", "hidden"),
        ("prev_epoch", False),
        ("prev_epoch", "hidden"),
        ("truncated", None),
    ],
)
def test_invalid_history_cannot_seed_run_tracking(tmp_path: Path, origin: str, field: str, value: object) -> None:
    svc, _ = _svc(tmp_path)
    _claim(svc, "hidden")
    svc._db.execute("UPDATE work_lease_log SET event=?", (origin,))

    # SQLite coerces booleans to integers. Corrupt the selected columns at the read boundary.
    def damaged(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> tuple[object, ...]:
        names = [col[0] for col in cursor.description]
        if "event" not in names:
            return row
        if field == "truncated":
            return row[:6]
        pos = names.index(field)
        return (*row[:pos], value, *row[pos + 1 :])

    svc._db.row_factory = damaged
    violations = svc.verify_work_lease_lineage(*KEY)
    assert any(v.startswith("invalid ") for v in violations)
    assert "hidden" not in " ".join(violations)


@pytest.mark.parametrize("epoch", [True, 1.5, "hidden"])
def test_live_epoch_must_be_an_integer(tmp_path: Path, epoch: object) -> None:
    svc, _ = _svc(tmp_path)
    _claim(svc, "run-1")
    svc._db.row_factory = lambda cur, row: (epoch, *row[1:]) if cur.description[0][0] == "epoch" else row
    assert svc.verify_work_lease_lineage(*KEY) == ["invalid live epoch"]


def test_reuse_dedup_key_includes_run_id(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _release(svc, _claim(svc, "run-a"))
    # Seed run-b with the same first epoch as run-a via a forged duplicate mint.
    _forge_mint(svc, epoch=1, run_id="run-b")
    _forge_mint(svc, epoch=3, run_id="run-a")
    _forge_mint(svc, epoch=3, run_id="run-b")
    violations = svc.verify_work_lease_lineage(*KEY)
    # Same (first, later) epoch pair for two distinct runs must report twice.
    assert violations.count("run_id reused epoch=1 epoch=3") == 2


def test_duplicate_epoch_for_same_run_is_regression(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _release(svc, _claim(svc, "run-reused"))
    _forge_mint(svc, epoch=1, run_id="run-reused")
    violations = svc.verify_work_lease_lineage(*KEY)
    assert any("regression" in v for v in violations)


def test_regressing_epoch_for_same_run_is_regression(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _release(svc, _claim(svc, "run-reused"))
    _forge_mint(svc, epoch=3, run_id="run-reused")
    _forge_mint(svc, epoch=2, run_id="run-reused")
    violations = svc.verify_work_lease_lineage(*KEY)
    assert any("regression" in v for v in violations)


def test_verify_is_snapshot_only_on_violation_paths(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _release(svc, _claim(svc, "run-reused"))
    _forge_mint(svc, epoch=2, run_id="run-reused")
    _forge_mint(svc, epoch=2, run_id="   ")
    before_changes = svc._db.total_changes
    counts_before = (
        svc._db.execute("SELECT COUNT(*) FROM work_leases").fetchone()[0],
        svc._db.execute("SELECT COUNT(*) FROM work_lease_log").fetchone()[0],
    )
    violations = svc.verify_work_lease_lineage(*KEY)
    assert violations
    assert svc._db.total_changes == before_changes
    counts_after = (
        svc._db.execute("SELECT COUNT(*) FROM work_leases").fetchone()[0],
        svc._db.execute("SELECT COUNT(*) FROM work_lease_log").fetchone()[0],
    )
    assert counts_after == counts_before


def test_run_reuse_does_not_mask_missing_predecessor_closure(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    _claim(svc, "private-run")
    _forge_mint(svc, epoch=2, run_id="private-run")
    violations = svc.verify_work_lease_lineage(*KEY)
    assert sorted(violations) == [
        "mint epoch=2 without closure of epoch=1",
        "run_id reused epoch=1 epoch=2",
    ]
