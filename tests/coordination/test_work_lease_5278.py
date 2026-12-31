"""TDD contract tests for shared work-lease table, epoch CAS, and claim log (#5278)."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path

import lane_exit
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from lane_exit import ContractError, LaneExitConfig, LaneExitService, LeaseConflictError, get_service

TOK, SEC = "test-bearer-token", "test-webhook-secret"  # pragma: allowlist secret
HDR, SHA_A, SHA_B = {"Authorization": f"Bearer {TOK}"}, "a" * 40, "b" * 40
K: dict[str, object] = {"repo": "Runner_Dashboard", "item_type": "issue", "item_number": 5278}


def _cfg() -> LaneExitConfig:
    return LaneExitConfig(TOK, "http://127.0.0.1:9/openbot", SEC, True, False, 0.0)


def _world(tmp_path: Path) -> tuple[TestClient, LaneExitService, list[float]]:
    t = [1_700_000_000.0]
    svc = LaneExitService(tmp_path / "le.sqlite3", config=_cfg(), clock=lambda: t[0], sender=lambda *_a: 202)
    app = FastAPI()
    app.dependency_overrides[get_service] = lambda: svc
    app.include_router(lane_exit.router)
    return TestClient(app), svc, t


def _b(**kw: object) -> dict[str, object]:
    return {**K, "holder": "cursor", "lane_id": "lane-a", "run_id": "run-1", "ttl_sec": 30, **kw}


def _c(c: TestClient, **kw: object) -> Response:
    return c.post("/api/coordination/leases/claim", json=_b(**kw), headers=HDR)


def _r(c: TestClient, tok: str | None = None, **kw: object) -> Response:
    b = {**K, "holder": "cursor", **({} if tok is None else {"lease_token": tok}), **kw}
    return c.post("/api/coordination/leases/release", json=b, headers=HDR)


@pytest.mark.parametrize("field", ["item_number", "ttl_sec", "expect_epoch"])
@pytest.mark.parametrize("value", [True, "1", 1.0, 2**63])
def test_invalid_work_lease_integer_never_reaches_storage(tmp_path: Path, field: str, value: object) -> None:
    client, svc, _ = _world(tmp_path)
    claim = {**_b(), field: value}
    assert _c(client, **{field: value}).status_code == 422
    with pytest.raises(ContractError):
        svc.claim(claim)
    assert svc.list_leases() == []
    assert svc.work_lease_log("Runner_Dashboard", "issue", 1) == []
    assert svc.work_lease_log("Runner_Dashboard", "issue", 5278) == []


@pytest.mark.parametrize("value", [True, "1", 1.0, 2**63])
def test_invalid_release_number_cannot_select_item_one(tmp_path: Path, value: object) -> None:
    client, svc, _ = _world(tmp_path)
    token = _c(client, item_number=1).json()["lease_token"]
    before = svc.list_leases()
    assert _r(client, token, item_number=value).status_code == 422
    with pytest.raises(ContractError):
        svc.release({**K, "holder": "cursor", "lease_token": token, "item_number": value})
    assert svc.list_leases() == before
    assert len(svc.work_lease_log("Runner_Dashboard", "issue", 1)) == 1


def test_work_lease_integer_boundaries_keep_stale_read_history(tmp_path: Path) -> None:
    client, svc, _ = _world(tmp_path)
    maximum = 2**63 - 1
    token = _c(client, item_number=maximum, expect_epoch=0).json()["lease_token"]
    stale = _c(client, item_number=maximum, expect_epoch=maximum)
    assert stale.status_code == 409 and "stale_read" in stale.json()["detail"]
    assert svc.work_lease_log("Runner_Dashboard", "issue", maximum)[-1]["prev_epoch"] == maximum
    assert _c(client, item_number=maximum, expect_epoch=1, lease_token=token).status_code == 200
    assert _r(client, token, item_number=maximum).status_code == 204


def test_late_release_and_two_lanes_same_holder(tmp_path: Path) -> None:
    """Panel th_9ebcc1173f3a red tests 1 & 2: stale release and same-holder second lane refused."""
    c, _svc, t = _world(tmp_path)
    b1 = _c(c).json()
    assert b1["epoch"] == 1 and b1["lease_token"]
    assert "held" in _c(c, lane_id="lane-b", run_id="run-dup").json()["detail"]
    assert c.get("/api/coordination/lane-exit/metrics", headers=HDR).json()["claim_collisions"] == 1
    t[0] += 31
    b2 = _c(c, lane_id="lane-b", run_id="run-2").json()
    assert b2["epoch"] == 2 and b2["lease_token"] != b1["lease_token"]
    assert _r(c, None).status_code == 422
    stale = _r(c, b1["lease_token"])
    assert stale.status_code == 409 and "stale_token" in stale.json()["detail"]
    r3 = _c(c, holder="claude", lane_id="lane-c", run_id="run-3")
    assert r3.status_code == 409 and "cursor" in r3.json()["detail"] and "epoch=2" in r3.json()["detail"]


@pytest.mark.parametrize(("item_type", "head"), [("issue", None), ("pr", SHA_A)])
def test_listed_work_lease_cannot_be_replayed_to_obtain_its_token(
    tmp_path: Path, item_type: str, head: str | None
) -> None:
    client, svc, clock = _world(tmp_path)
    minted = _c(client, item_type=item_type, head_sha=head).json()
    listed = client.get("/api/coordination/leases", headers=HDR).json()["leases"]
    (row,) = listed
    assert "lease_token" not in row
    clock[0] += 10
    replay = {field: row[field] for field in (*K, "holder", "lane_id", "run_id", "head_sha")}
    replay.update(expect_epoch=row["epoch"], ttl_sec=120)
    for extra, reason in [({}, "token_required"), ({"lease_token": "wrong"}, "stale_token")]:
        refused = _c(client, **replay, **extra)
        assert refused.status_code == 409
        assert reason in refused.json()["detail"]
        assert minted["lease_token"] not in refused.text
        assert svc.list_leases() == listed

    renewed = _c(client, **replay, lease_token=minted["lease_token"]).json()
    for field in ("epoch", "started_at", "lease_token"):
        assert renewed[field] == minted[field]
    assert renewed["expires_at"] == clock[0] + 120
    history = svc.work_lease_log("Runner_Dashboard", item_type, 5278)
    assert [(event["event"], event["outcome"]) for event in history] == [
        ("minted", "accepted"),
        ("token_required", "rejected"),
        ("stale_token", "rejected"),
        ("renewed", "accepted"),
    ]


@pytest.mark.parametrize("rival_repo", ["Runner_Dashboard", "runner_dashboard"])
def test_two_hosts_racing_for_same_pr_produce_exactly_one_claim(tmp_path: Path, rival_repo: str) -> None:
    """Two independent host instances on one shared DB produce exactly one winner."""
    db, t = tmp_path / "shared.sqlite3", [1_700_000_000.0]
    hosts = [LaneExitService(db, config=_cfg(), clock=lambda: t[0], sender=lambda *_a: 202) for _ in range(2)]
    barrier, out = threading.Barrier(2), []

    def compete(svc: LaneExitService, tag: str) -> None:
        barrier.wait(2)
        try:
            q = _b(item_type="pr", item_number=99, holder=tag, lane_id=tag, run_id=tag, head_sha=SHA_A, expect_epoch=0)
            if tag == "b":
                q["repo"] = rival_repo
            epoch = svc.claim(q)["epoch"]
            assert isinstance(epoch, int)
            out.append(("win", epoch))
        except LeaseConflictError:
            out.append(("conflict", 409))

    ts = [threading.Thread(target=compete, args=(hosts[i], tag)) for i, tag in enumerate(("a", "b"))]
    for th in ts:
        th.start()
    for th in ts:
        th.join(5)
    assert sorted(out) == [("conflict", 409), ("win", 1)]
    log = hosts[0].work_lease_log("Runner_Dashboard", "pr", 99)
    assert sum(1 for row in log if row["event"] == "minted" and row["outcome"] == "accepted") == 1
    assert hosts[0].verify_work_lease_lineage("Runner_Dashboard", "pr", 99) == []


def test_pr_claim_requires_head_before_mint_or_reclaim(tmp_path: Path) -> None:
    client, svc, now = _world(tmp_path)
    key = ("Runner_Dashboard", "pr", 5278)
    missing = _c(client, item_type="pr")
    assert missing.status_code == 422 and "head_sha" in missing.json()["detail"]
    assert _c(client, item_type="pr", head_sha=None).status_code == 422
    assert svc.list_leases() == []
    assert svc.work_lease_log(*key) == []

    first = _c(client, item_type="pr", head_sha=SHA_A).json()
    assert first["epoch"] == 1 and first["head_sha"] == SHA_A
    history = svc.work_lease_log(*key)
    now[0] += 30
    assert _c(client, item_type="pr", run_id="next", expect_epoch=1).status_code == 422
    assert svc.work_lease_log(*key) == history
    second = _c(client, item_type="pr", run_id="next", expect_epoch=1, head_sha=SHA_B).json()
    assert second["epoch"] == 2 and second["head_sha"] == SHA_B


def test_pr_claim_requires_head_in_service_and_on_renewal(tmp_path: Path) -> None:
    client, svc, now = _world(tmp_path)
    with pytest.raises(ContractError, match="head_sha"):
        svc.claim(_b(item_type="pr"))
    assert svc.claim(_b())["head_sha"] is None
    lease = svc.claim(_b(item_type="pr", head_sha=SHA_A))
    token = lease["lease_token"]
    before = svc.list_leases()
    now[0] += 5
    assert _c(client, item_type="pr", lease_token=token).status_code == 422
    mismatch = _c(client, item_type="pr", lease_token=token, head_sha=SHA_B)
    assert mismatch.status_code == 409 and "head_mismatch" in mismatch.json()["detail"]
    assert svc.list_leases() == before
    renewed = _c(client, item_type="pr", lease_token=token, head_sha=SHA_A).json()
    assert renewed["head_sha"] == SHA_A and renewed["epoch"] == lease["epoch"]
    assert renewed["expires_at"] == now[0] + 30


def test_stale_read_expect_epoch_and_release_epoch_monotonicity(tmp_path: Path) -> None:
    """Release never deletes rows; stale expect_epoch and reused run_id cannot claim."""
    c, svc, t = _world(tmp_path)
    b1 = _c(c, expect_epoch=0).json()
    row = c.get("/api/coordination/leases", params={"repo": "Runner_Dashboard"}, headers=HDR).json()["leases"][0]
    assert row["epoch"] == 1 and row["state"] == "active" and row["started_at"] == b1["started_at"]
    assert "lease_token" not in row
    assert "stale_read" in _c(c, holder="claude", lane_id="b", run_id="r2", expect_epoch=0).json()["detail"]
    assert _r(c, b1["lease_token"]).status_code == 204
    b2 = _c(c, holder="claude", lane_id="b", run_id="r2", expect_epoch=1)
    assert b2.status_code == 200 and b2.json()["epoch"] == 2
    t[0] += 31
    assert _c(c, holder="claude", lane_id="b", run_id="r2", lease_token=b2.json()["lease_token"]).status_code == 409
    assert svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278) == []


def _seed_legacy_lease(db: Path) -> None:
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE work_leases (repo TEXT NOT NULL, item_type TEXT NOT NULL, item_number INTEGER NOT NULL,"
        " holder TEXT NOT NULL, lane_id TEXT NOT NULL, run_id TEXT NOT NULL, ttl_sec INTEGER NOT NULL,"
        " expires_at REAL NOT NULL, claimed_at REAL NOT NULL, PRIMARY KEY (repo, item_type, item_number))"
    )
    conn.execute(
        "INSERT INTO work_leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("Runner_Dashboard", "issue", 77, "cursor", "lane-a", "r0", 30, 1700000030.0, 1700000000.0),
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("migrated", [False, True])
def test_extra_baseline_cannot_replace_work_lease_history(tmp_path: Path, migrated: bool) -> None:
    if migrated:
        _seed_legacy_lease(tmp_path / "le.sqlite3")
    _, svc, _ = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 77)
    if not migrated:
        svc.claim(_b(item_number=77))
    assert svc.verify_work_lease_lineage(*key) == []

    svc._db.execute(
        "INSERT INTO work_lease_log (repo, item_type, item_number, event, outcome, epoch, prev_epoch, "
        "holder, lane_id, run_id, head_sha, reason, at) "
        "SELECT lower(repo), item_type, item_number, 'baseline', 'accepted', epoch, epoch - 1, "
        "'replacement', lane_id, run_id, head_sha, 'pre_upgrade', claimed_at FROM work_leases"
    )
    svc._db.execute("UPDATE work_leases SET holder='replacement'")
    assert svc.verify_work_lease_lineage(*key) == [
        "invalid baseline at decision 2",
        "work lease row identity mismatch epoch=1",
    ]


@pytest.mark.parametrize(
    ("outcome", "epoch", "previous"),
    [
        ("rejected", 1, 0),
        ("accepted", 0, -1),
        ("accepted", 1, None),
        ("accepted", 1, 1),
        ("accepted", 1.5, 0),
        ("accepted", "broken", 0),
    ],
)
def test_invalid_initial_work_lease_baseline(tmp_path: Path, outcome: str, epoch: object, previous: int | None) -> None:
    _seed_legacy_lease(tmp_path / "le.sqlite3")
    _, svc, _ = _world(tmp_path)
    if epoch == 0:
        svc._db.execute("UPDATE work_leases SET epoch=0")
    svc._db.execute("UPDATE work_lease_log SET outcome=?, epoch=?, prev_epoch=?", (outcome, epoch, previous))
    assert "invalid baseline at decision 1" in svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 77)


def test_migration_placeholder_cannot_release_a_work_lease(tmp_path: Path) -> None:
    _seed_legacy_lease(tmp_path / "le.sqlite3")
    client, svc, clock = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 77)
    original = svc.list_leases()
    (lease,) = original
    placeholder = f"legacy:{lease['epoch']}:{lease['run_id']}"
    refused = _r(client, placeholder, item_number=77)
    assert refused.status_code == 409
    assert "stale_token" in refused.json()["detail"]
    assert placeholder not in refused.text
    assert svc.list_leases() == original
    baseline, rejection = svc.work_lease_log(*key)
    assert baseline["event"] == "baseline"
    assert (rejection["event"], rejection["outcome"], rejection["reason"]) == ("release", "rejected", "stale_token")
    assert rejection["epoch"] == lease["epoch"]
    assert placeholder not in str(rejection)
    assert svc.verify_work_lease_lineage(*key) == []
    svc._db.execute("UPDATE work_lease_log SET run_id=NULL WHERE event='baseline'")
    assert svc.verify_work_lease_lineage(*key) == [
        "invalid baseline actor epoch=1",
        "work lease row identity mismatch epoch=1",
    ]
    svc._db.execute("UPDATE work_lease_log SET run_id='r0' WHERE event='baseline'")

    clock[0] += 30
    successor = _c(client, item_number=77, run_id="next", expect_epoch=1).json()
    assert successor["epoch"] == 2
    assert _r(client, successor["lease_token"], item_number=77).status_code == 204
    assert svc.list_leases() == []
    assert svc.verify_work_lease_lineage(*key) == []


def test_key_spaces_head_sha_dbc_forgery_and_migration(tmp_path: Path) -> None:
    """Issue/PR key spaces, exact 40-hex head_sha, DbC, forged log, and legacy DB migration."""
    c, svc, t = _world(tmp_path)
    assert _c(c, item_number=42).json()["epoch"] == 1
    assert _c(c, item_type="pr", item_number=42, run_id="r-pr", head_sha=SHA_A).json()["epoch"] == 1
    assert _c(c, item_type="pr", item_number=43, run_id="r-bad", head_sha="deadbeef").status_code == 422
    assert _c(c, item_number=43, run_id="r-bool", expect_epoch=True).status_code == 422
    with pytest.raises(ContractError):
        svc.work_lease_log("Runner_Dashboard", "pr", 42, limit=True)
    assert "head_mismatch" in _c(c, item_type="pr", item_number=42, run_id="r-pr", head_sha=SHA_B).json()["detail"]
    t[0] += 31
    for step, actor in enumerate(("cursor", "claude", "codex"), start=2):
        rec = svc.claim(
            _b(item_type="pr", item_number=42, holder=actor, lane_id=f"l{step}", run_id=f"r{step}", head_sha=SHA_A)
        )
        assert rec["epoch"] == step
        svc.release({**K, "item_type": "pr", "item_number": 42, "holder": actor, "lease_token": rec["lease_token"]})
    assert svc.verify_work_lease_lineage("Runner_Dashboard", "pr", 42) == []
    svc._db.execute(
        "INSERT INTO work_lease_log (repo, item_type, item_number, event, outcome, epoch, prev_epoch, at) "
        "VALUES ('Runner_Dashboard', 'pr', 42, 'minted', 'accepted', 2, 1, 1700000100.0)"
    )
    assert svc.verify_work_lease_lineage("Runner_Dashboard", "pr", 42)

    db = tmp_path / "legacy.sqlite3"
    _seed_legacy_lease(db)
    lt = [1_700_000_010.0]
    lsvc = LaneExitService(db, config=_cfg(), clock=lambda: lt[0], sender=lambda *_a: 202)
    assert lsvc.list_leases("Runner_Dashboard")[0]["epoch"] == 1
    with pytest.raises(LeaseConflictError):
        lsvc.claim(_b(item_number=77, lane_id="lane-b", run_id="r1"))
    # The migration placeholder is derived from public fields, never minted for a caller.
    with pytest.raises(LeaseConflictError, match="stale_token"):
        lsvc.claim(_b(item_number=77, run_id="r0", lease_token="legacy:1:r0"))
    assert lsvc.list_leases()[0]["expires_at"] == 1700000030.0
    lt[0] += 30
    assert lsvc.claim(_b(item_number=77, lane_id="lane-b", run_id="r1", expect_epoch=1))["epoch"] == 2
    assert lsvc.verify_work_lease_lineage("Runner_Dashboard", "issue", 77) == []


@pytest.mark.parametrize("event", ["renewed", "released", "abandoned"])
def test_lineage_rejects_superseded_epoch_at_decision_time(tmp_path: Path, event: str) -> None:
    _, svc, now = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    first = svc.claim(_b())
    now[0] += 31
    second = svc.claim(_b(run_id="run-2"))
    assert second["epoch"] == 2
    with pytest.raises(LeaseConflictError, match="stale_token"):
        svc.release({**K, "holder": "cursor", "lease_token": first["lease_token"]})
    svc.claim(_b(run_id="run-2", lease_token=second["lease_token"]))
    if event == "released":
        svc.release({**K, "holder": "cursor", "lease_token": second["lease_token"]})
    else:
        now[0] += 31
    assert svc.claim(_b(run_id="run-3"))["epoch"] == 3
    assert svc.verify_work_lease_lineage(*key) == []

    # Epoch 1 existed, but only epoch 2 could be acted on at this point in the log.
    changed = svc._db.execute(
        "UPDATE work_lease_log SET epoch=1 WHERE epoch=2 AND event=? AND outcome='accepted'", (event,)
    )
    assert changed.rowcount == 1
    expected = [f"superseded {event} epoch=1 current=2"]
    if event != "renewed":
        expected.append("mint epoch=3 without closure of epoch=2")
    assert svc.verify_work_lease_lineage(*key) == expected


@pytest.mark.parametrize("origin", ["released", "expired", "migrated"])
@pytest.mark.parametrize("damage", ["missing", "rejected"])
def test_lineage_requires_closure_before_successor(tmp_path: Path, origin: str, damage: str) -> None:
    if origin == "migrated":
        _seed_legacy_lease(tmp_path / "le.sqlite3")
    _, svc, clock = _world(tmp_path)
    key = ("runner_dashboard", "issue", 77)
    if origin != "migrated":
        first = svc.claim(_b(item_number=77))
        if origin == "released":
            svc.release({**K, "item_number": 77, "holder": "cursor", "lease_token": first["lease_token"]})
    clock[0] += 31
    svc.claim(_b(item_number=77, run_id="run-2", expect_epoch=1))
    clock[0] += 31
    svc.claim(_b(item_number=77, run_id="run-3", expect_epoch=2))
    assert svc.verify_work_lease_lineage(*key) == []

    # The final row and the later reclaim still agree. Only the first boundary is broken.
    where = "WHERE epoch=1 AND event IN ('released', 'abandoned')"
    if damage == "missing":
        changed = svc._db.execute(f"DELETE FROM work_lease_log {where}")
    else:
        changed = svc._db.execute(f"UPDATE work_lease_log SET outcome='rejected' {where}")
    assert changed.rowcount == 1
    assert svc.verify_work_lease_lineage(*key) == ["mint epoch=2 without closure of epoch=1"]


@pytest.mark.parametrize("closure", ["released", "abandoned"])
@pytest.mark.parametrize("event", ["renewed", "released", "abandoned"])
def test_lineage_rejects_accepted_events_after_closure(tmp_path: Path, closure: str, event: str) -> None:
    _, svc, clock = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    first = svc.claim(_b())
    svc.claim(_b(lease_token=first["lease_token"]))
    if closure == "released":
        svc.release({**K, "holder": "cursor", "lease_token": first["lease_token"]})
    else:
        clock[0] += 31
    second = svc.claim(_b(run_id="run-2"))
    svc.claim(_b(run_id="run-2", lease_token=second["lease_token"]))
    assert svc.verify_work_lease_lineage(*key) == []

    # Replace the legal renewal/close pair with a close followed by another decision.
    changed = svc._db.execute(
        "UPDATE work_lease_log SET event=CASE WHEN event='renewed' THEN ? ELSE ? END "
        "WHERE epoch=1 AND event IN ('renewed', 'released', 'abandoned')",
        (closure, event),
    )
    assert changed.rowcount == 2
    assert svc.verify_work_lease_lineage(*key) == [f"{event} on closed epoch=1 ({closure})"]
    svc._db.execute(
        "UPDATE work_lease_log SET outcome='rejected' WHERE id=(SELECT MAX(id) FROM work_lease_log WHERE epoch=1)"
    )
    assert svc.verify_work_lease_lineage(*key) == []


def test_lineage_reads_one_snapshot_across_concurrent_reclaim(tmp_path: Path) -> None:
    _, reader, now = _world(tmp_path)
    writer = LaneExitService(tmp_path / "le.sqlite3", config=_cfg(), clock=lambda: now[0], sender=lambda *_: 202)
    assert reader.claim(_b())["epoch"] == 1
    now[0] += 31
    committed: list[object] = []

    def reclaim_before_live_read(sql: str) -> None:
        if sql.startswith("SELECT") and " FROM work_leases " in sql:
            committed.append(writer.claim(_b(run_id="run-2", expect_epoch=1))["epoch"])

    reader._db.set_trace_callback(reclaim_before_live_read)
    try:
        violations = reader.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278)
    finally:
        reader._db.set_trace_callback(None)
    assert committed == [2]
    assert violations == []
    assert not reader._db.in_transaction
    assert reader.list_leases()[0]["epoch"] == 2
    assert reader.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278) == []


def test_lineage_requires_a_durable_row_only_after_mint(tmp_path: Path) -> None:
    _, svc, _ = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    assert svc.verify_work_lease_lineage(*key) == []
    with pytest.raises(LeaseConflictError, match="stale_read"):
        svc.claim(_b(expect_epoch=1))
    assert svc.verify_work_lease_lineage(*key) == []
    lease = svc.claim(_b())
    svc.release({**K, "holder": "cursor", "lease_token": lease["lease_token"]})
    assert svc.verify_work_lease_lineage(*key) == []
    svc._db.execute("UPDATE work_leases SET epoch=2")
    assert svc.verify_work_lease_lineage(*key) == ["live epoch 2 != logged 1"]
    svc._db.execute("DELETE FROM work_leases")
    assert svc.verify_work_lease_lineage(*key) == ["missing work lease for logged epoch 1"]


@pytest.mark.parametrize(("released", "wrong_state"), [(True, "active"), (False, "released"), (False, "unknown")])
def test_lineage_checks_final_work_lease_state(tmp_path: Path, released: bool, wrong_state: str) -> None:
    _, svc, clock = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    first = svc.claim(_b())
    clock[0] += 31
    # Expiry alone does not close the stored row. Reclaim abandons it and mints epoch 2 atomically.
    assert svc.verify_work_lease_lineage(*key) == []
    second = svc.claim(_b(run_id="run-2"))
    if released:
        svc.release({**K, "holder": "cursor", "lease_token": second["lease_token"]})
    with pytest.raises(LeaseConflictError, match="stale_token"):
        svc.release({**K, "holder": "cursor", "lease_token": first["lease_token"]})
    assert svc.verify_work_lease_lineage(*key) == []

    # Inject pre-constraint data without bypassing the lineage reader.
    svc._db.execute("PRAGMA ignore_check_constraints=ON")
    try:
        svc._db.execute("UPDATE work_leases SET state=?", (wrong_state,))
    finally:
        svc._db.execute("PRAGMA ignore_check_constraints=OFF")
    assert svc.verify_work_lease_lineage(*key) == ["work lease row state mismatch epoch=2"]


def test_lineage_rejects_terminal_abandonment(tmp_path: Path) -> None:
    _, svc, _ = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    lease = svc.claim(_b())
    svc.release({**K, "holder": "cursor", "lease_token": lease["lease_token"]})
    assert svc.verify_work_lease_lineage(*key) == []

    svc._db.execute("UPDATE work_lease_log SET event='abandoned' WHERE event='released'")
    assert svc.verify_work_lease_lineage(*key) == ["abandoned epoch=1 without successor"]


def test_lineage_read_error_releases_snapshot(tmp_path: Path) -> None:
    _, svc, _ = _world(tmp_path)
    svc._db.execute("DROP TABLE work_lease_log")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278)
    assert not svc._db.in_transaction


def test_cancelled_begin_releases_work_lease_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, svc, _ = _world(tmp_path)
    _, peer, _ = _world(tmp_path)
    db = svc._db
    key = ("Runner_Dashboard", "issue", 5278)

    class InterruptBegin:
        @property
        def in_transaction(self) -> bool:
            return db.in_transaction

        def execute(self, sql: str) -> sqlite3.Cursor:
            cursor = db.execute(sql)
            if sql == "BEGIN IMMEDIATE":
                assert db.in_transaction
                raise asyncio.CancelledError
            return cursor

    with monkeypatch.context() as patch:
        patch.setattr(svc, "_db", InterruptBegin())
        with pytest.raises(asyncio.CancelledError):
            svc.claim(_b())

    assert not db.in_transaction
    assert peer.list_leases() == svc.list_leases() == []
    assert peer.work_lease_log(*key) == svc.work_lease_log(*key) == []
    lease = peer.claim(_b())
    assert lease["epoch"] == 1
    svc.release({**K, "holder": "cursor", "lease_token": lease["lease_token"]})
    assert peer.verify_work_lease_lineage(*key) == []


def test_nested_work_lease_begin_preserves_outer_transaction(tmp_path: Path) -> None:
    _, svc, _ = _world(tmp_path)
    svc._db.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
            svc.claim(_b())
        assert svc._db.in_transaction
    finally:
        svc._db.rollback()


@pytest.mark.parametrize("operation", ["claim", "release"])
def test_refused_commit_preserves_work_lease_and_log(tmp_path: Path, operation: str) -> None:
    """A failed commit must not leak pending changes to the next request."""
    _, svc, _ = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    release = {**K, "holder": "cursor"}
    if operation == "release":
        release["lease_token"] = svc.claim(_b())["lease_token"]
    before = svc.list_leases()
    history = svc.work_lease_log(*key)

    def refuse_commit(action: int, arg: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    svc._db.set_authorizer(refuse_commit)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            if operation == "release":
                svc.release(release)
            else:
                svc.claim(_b())
    finally:
        svc._db.set_authorizer(None)

    assert svc.list_leases() == before
    assert svc.work_lease_log(*key) == history
    assert not svc._db.in_transaction
    if operation == "release":
        svc.release(release)
        assert svc.list_leases() == []
    else:
        assert svc.claim(_b())["epoch"] == 1
    assert len(svc.work_lease_log(*key)) == len(history) + 1
    assert svc.verify_work_lease_lineage(*key) == []


def test_repo_case_preserves_one_work_lease_history_after_restart(tmp_path: Path) -> None:
    client, original, now = _world(tmp_path)
    first = _c(client).json()
    alias = "RUNNER_dashboard"
    key = (alias, "issue", 5278)
    other = LaneExitService(tmp_path / "le.sqlite3", config=_cfg(), clock=lambda: now[0], sender=lambda *_: 202)
    assert other.list_leases(alias) == original.list_leases()
    assert _c(client, repo=alias, run_id="rival").status_code == 409
    renewed = other.claim(_b(repo=alias, lease_token=first["lease_token"], ttl_sec=60))
    assert renewed["repo"] == first["repo"]
    assert renewed["lease_token"] == first["lease_token"]
    assert _r(client, first["lease_token"], repo=alias).status_code == 204
    assert _c(client, repo=alias).status_code == 409  # Reusing run-1 remains forbidden.
    next_epoch = other.claim(_b(repo=alias, run_id="run-2", expect_epoch=1))
    assert next_epoch["epoch"] == 2 and next_epoch["repo"] == first["repo"]
    assert original.list_leases() == other.list_leases(alias)
    assert len(original.list_leases()) == 1
    history = other.work_lease_log(*key)
    assert history == original.work_lease_log(first["repo"], "issue", 5278)
    assert [e["event"] for e in history] == ["minted", "held", "renewed", "released", "lease_expired", "minted"]
    assert other.verify_work_lease_lineage(*key) == []


def test_case_variant_expired_reclaim_preserves_key_boundaries(tmp_path: Path) -> None:
    _, svc, now = _world(tmp_path)
    assert svc.claim(_b(repo="org/Project"))["epoch"] == 1
    assert svc.claim(_b(repo="other/project"))["epoch"] == 1
    assert svc.claim(_b(repo="ORG/project", item_type="pr", head_sha=SHA_A))["epoch"] == 1
    now[0] += 31
    assert svc.claim(_b(repo="ORG/PROJECT", run_id="run-2"))["epoch"] == 2
    assert [r["event"] for r in svc.work_lease_log("org/project", "issue", 5278)] == ["minted", "abandoned", "minted"]
    assert svc.verify_work_lease_lineage("org/Project", "issue", 5278) == []


def test_ambiguous_pre_upgrade_repo_case_never_picks_a_holder(tmp_path: Path) -> None:
    client, svc, now = _world(tmp_path)
    first = _c(client).json()
    # Simulate a second row left by a case-sensitive writer before the upgrade.
    svc._db.execute(
        "INSERT INTO work_leases (repo,item_type,item_number,holder,lane_id,run_id,ttl_sec,expires_at,claimed_at,"
        "started_at,lease_token) VALUES ('runner_dashboard','issue',5278,'other','b','rival',30,?,?,?,'other-token')",
        (now[0] + 30, now[0], now[0]),
    )
    client, reopened, _ = _world(tmp_path)
    before = reopened.list_leases()
    assert len(before) == 2
    for response in (_c(client, lease_token=first["lease_token"]), _r(client, first["lease_token"])):
        assert response.status_code == 409 and "ambiguous_repo" in response.json()["detail"]
        assert first["lease_token"] not in response.text
    assert reopened.list_leases() == before
    history = reopened.work_lease_log("RUNNER_DASHBOARD", "issue", 5278)
    assert [(r["outcome"], r["reason"]) for r in history[-2:]] == [("rejected", "ambiguous_repo")] * 2
    assert reopened.verify_work_lease_lineage("runner_dashboard", "issue", 5278) == ["ambiguous_repo"]
    assert _c(client, item_number=5279).status_code == 200


@pytest.mark.parametrize("origin", ["baseline", "minted"])
@pytest.mark.parametrize("column", ["epoch", "prev_epoch", "live"])
def test_boolean_is_not_a_logged_epoch(tmp_path: Path, origin: str, column: str) -> None:
    if origin == "baseline":
        _seed_legacy_lease(tmp_path / "le.sqlite3")
    _, svc, _ = _world(tmp_path)
    if origin == "minted":
        svc.claim(_b(item_number=77))

    # SQLite stores booleans as integers. Exercise typed rows at the read boundary.
    def typed_row(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> tuple[object, ...]:
        names = [field[0] for field in cursor.description]
        if column == "live" and "state" in names:
            return (True, *row[1:])
        if column != "live" and "event" in names:
            index = names.index(column)
            return (*row[:index], bool(row[index]), *row[index + 1 :])
        return row

    svc._db.row_factory = typed_row
    assert svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 77)


@pytest.mark.parametrize("field", ["holder", "lane_id", "run_id"])
@pytest.mark.parametrize("migrated", [False, True])
def test_lineage_rejects_matching_blank_actors(tmp_path: Path, field: str, migrated: bool) -> None:
    if migrated:
        _seed_legacy_lease(tmp_path / "le.sqlite3")
    _, svc, _ = _world(tmp_path)
    if not migrated:
        svc.claim(_b(item_number=77))
    for table in ("work_lease_log", "work_leases"):
        svc._db.execute(f"UPDATE {table} SET {field}='  '")
    assert svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 77)


@pytest.mark.parametrize("damage", ["epoch=2.5", "epoch='broken'", "run_id='run-1'", "epoch=1"])
def test_previous_closure_cannot_authorize_another_successor(tmp_path: Path, damage: str) -> None:
    _, svc, clock = _world(tmp_path)
    for run in ("run-1", "run-2", "run-3"):
        svc.claim(_b(run_id=run))
        clock[0] += 31
    svc._db.execute(f"UPDATE work_lease_log SET {damage} WHERE event='abandoned' AND epoch=2")
    assert "mint epoch=3 without closure of epoch=2" in svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278)


@pytest.mark.parametrize("event", ["held", "stale_read", "release"])
@pytest.mark.parametrize("bad", [-1, 0, 1.5, 2, "broken", b"1", float("inf")])
def test_rejection_must_record_the_epoch_at_decision_time(tmp_path: Path, event: str, bad: object) -> None:
    _, svc, clock = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    svc.claim(_b())
    with pytest.raises(LeaseConflictError):
        if event == "release":
            svc.release(_b(lease_token="stale"))
        else:
            svc.claim(_b(holder="other", expect_epoch=0 if event == "stale_read" else 1))
    clock[0] += 31
    svc.claim(_b(run_id="run-2"))
    assert svc.verify_work_lease_lineage(*key) == []
    assert svc._db.execute("UPDATE work_lease_log SET epoch=? WHERE event=?", (bad, event)).rowcount == 1
    before = svc._db.total_changes
    assert svc.verify_work_lease_lineage(*key) == ["invalid rejected epoch at decision 2"]
    assert svc._db.total_changes == before
    assert not svc._db.in_transaction


@pytest.mark.parametrize("bad", [None, -1, 0, 1.5, "broken", b"1", float("-inf")])
def test_absent_key_stale_read_requires_a_different_valid_expectation(tmp_path: Path, bad: object) -> None:
    _, svc, _ = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    with pytest.raises(LeaseConflictError, match="stale_read"):
        svc.claim(_b(expect_epoch=2**63 - 1))
    with pytest.raises(LeaseConflictError, match="stale_token"):
        svc.claim(_b(lease_token="old"))
    with pytest.raises(LeaseConflictError, match="stale_token"):
        svc.release(_b(lease_token="old"))
    svc.claim(_b())
    assert svc.verify_work_lease_lineage(*key) == []
    svc._db.execute("UPDATE work_lease_log SET prev_epoch=? WHERE event='stale_read'", (bad,))
    assert svc.verify_work_lease_lineage(*key) == ["invalid rejected epoch at decision 1"]


@pytest.mark.parametrize("column", ["epoch", "prev_epoch"])
@pytest.mark.parametrize("bad", [True, False, 1.0, 0.0, 2**63])
def test_rejected_epoch_requires_sqlite_integer(tmp_path: Path, column: str, bad: object) -> None:
    _, svc, _ = _world(tmp_path)
    svc.claim(_b())
    with pytest.raises(LeaseConflictError, match="stale_read"):
        svc.claim(_b(expect_epoch=0))

    def typed_row(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> tuple[object, ...]:
        fields = [col[0] for col in cursor.description]
        if "event" in fields and row[fields.index("event")] == "stale_read":
            i = fields.index(column)
            return (*row[:i], bad, *row[i + 1 :])
        return row

    svc._db.row_factory = typed_row
    assert svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278) == ["invalid rejected epoch at decision 2"]


def test_reconciled_alias_rejections_keep_the_unresolved_zero_sentinel(tmp_path: Path) -> None:
    _, svc, _ = _world(tmp_path)
    svc.claim(_b())
    svc._db.execute(
        "INSERT INTO work_leases (repo,item_type,item_number,holder,lane_id,run_id,ttl_sec,expires_at,claimed_at) "
        "VALUES ('runner_dashboard','issue',5278,'other','b','rival',30,130,100)"
    )
    with pytest.raises(LeaseConflictError, match="ambiguous_repo"):
        svc.claim(_b())
    with pytest.raises(LeaseConflictError, match="ambiguous_repo"):
        svc.release(_b(lease_token="old"))
    svc._db.execute("DELETE FROM work_leases WHERE repo='runner_dashboard'")
    assert svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278) == []


@pytest.mark.parametrize("prior", ["active", "released", "baseline"])
@pytest.mark.parametrize("operation", ["claim", "renew", "release"])
def test_missing_work_lease_cannot_reset_logged_epoch(tmp_path: Path, prior: str, operation: str) -> None:
    """An incomplete restore is not a free key, even after a restart and a change of spelling."""
    key = ("Runner_Dashboard", "issue", 77)
    if prior == "baseline":
        _seed_legacy_lease(tmp_path / "le.sqlite3")
    client, svc, _ = _world(tmp_path)
    token = "unissued"
    if prior != "baseline":
        token = _c(client, item_number=77).json()["lease_token"]
        if prior == "released":
            assert _r(client, token, item_number=77).status_code == 204
    assert _c(client, item_number=77, expect_epoch=99).status_code == 409
    history = svc.work_lease_log(*key)
    svc._db.execute("DELETE FROM work_leases")
    svc._db.close()

    client, svc, _ = _world(tmp_path)
    target = {"repo": "runner_dashboard", "item_number": 77}
    if operation == "release":
        result = _r(client, token, **target)
    elif operation == "renew":
        result = _c(client, lease_token=token, **target)
    else:
        result = _c(client, holder="other", run_id="new", expect_epoch=0, **target)
    assert result.status_code == 409
    assert "missing work lease" in result.json()["detail"]
    assert not svc._db.in_transaction
    assert svc._db.execute("SELECT * FROM work_leases").fetchall() == []
    assert svc.work_lease_log(*key) == history


def test_missing_work_lease_only_blocks_its_own_key_with_accepted_history(tmp_path: Path) -> None:
    client, svc, _ = _world(tmp_path)
    assert _c(client, item_type="pr", head_sha=SHA_A).status_code == 200
    svc._db.execute("DELETE FROM work_leases")
    assert _c(client, expect_epoch=1).status_code == 409
    assert _c(client, expect_epoch=0).json()["epoch"] == 1
    assert _c(client, item_type="pr", head_sha=SHA_A, repo="other").json()["epoch"] == 1
    assert _c(client, item_type="pr", head_sha=SHA_A, item_number=1).json()["epoch"] == 1


@pytest.mark.parametrize("operation", ["reclaim", "renew", "release"])
@pytest.mark.parametrize("same_epoch_renewal", [False, True])
def test_restored_work_lease_cannot_overrule_newer_decisions(
    tmp_path: Path, operation: str, same_epoch_renewal: bool
) -> None:
    client, svc, clock = _world(tmp_path)
    key = ("Runner_Dashboard", "issue", 5278)
    token = _c(client).json()["lease_token"]
    if operation == "reclaim" and not same_epoch_renewal:
        assert _r(client, token).status_code == 204
    svc._db.execute("CREATE TEMP TABLE snapshot AS SELECT * FROM work_leases")
    if same_epoch_renewal:
        # A restore can erase an extension or bring back a longer deadline on the same token.
        clock[0] += 10
        extend = operation == "reclaim"
        renewed = _c(client, lease_token=token, ttl_sec=60 if extend else 5)
        assert renewed.json()["lease_token"] == token
        clock[0] += 20 if extend else 5
    elif operation == "reclaim":
        assert _c(client, run_id="second").json()["epoch"] == 2
    else:
        assert _r(client, token).status_code == 204
    assert _c(client, expect_epoch=99).status_code == 409
    svc._db.execute("INSERT OR REPLACE INTO work_leases SELECT * FROM snapshot")
    before = svc._db.execute("SELECT * FROM work_leases").fetchone()
    history = svc.work_lease_log(*key)

    alias = "runner_dashboard"
    if operation == "reclaim":
        result = _c(client, repo=alias, run_id="third", expect_epoch=1)
    elif operation == "renew":
        result = _c(client, repo=alias, lease_token=token)
    else:
        result = _r(client, token, repo=alias)
    assert result.status_code == 409, result.text
    assert "history" in result.json()["detail"]
    assert token not in result.text
    assert not svc._db.in_transaction
    assert svc._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert svc.work_lease_log(*key) == history
    assert _c(client, item_type="pr", head_sha=SHA_A).status_code == 200


@pytest.mark.parametrize("action", ["reclaim", "renew", "release"])
def test_same_time_pr_renewal_survives_a_partial_restore(tmp_path: Path, action: str) -> None:
    client, writer, now = _world(tmp_path)
    first = _c(client, item_type="pr", head_sha=SHA_A).json()
    token = first["lease_token"]
    writer._db.execute("CREATE TEMP TABLE prior AS SELECT * FROM work_leases")
    ttl = 60 if action == "reclaim" else 5
    renewed = _c(client, item_type="pr", head_sha=SHA_A, lease_token=token, ttl_sec=ttl).json()
    assert renewed["claimed_at"] == first["claimed_at"] == now[0]
    assert renewed["expires_at"] == now[0] + ttl
    rejected = _c(client, item_type="pr", head_sha=SHA_B, expect_epoch=0)
    assert rejected.status_code == 409 and "stale_read" in rejected.json()["detail"]
    writer._db.execute("INSERT OR REPLACE INTO work_leases SELECT * FROM prior")

    # A second hub sees the original row but the complete decision log.
    other, reader, clock = _world(tmp_path)
    clock[0] = min(first["expires_at"], renewed["expires_at"])
    before = reader._db.execute("SELECT * FROM work_leases").fetchall()
    history = reader._db.execute("SELECT * FROM work_lease_log ORDER BY id").fetchall()
    key = {"repo": "runner_dashboard", "item_type": "pr"}
    if action == "reclaim":
        response = _c(other, **key, head_sha=SHA_B, holder="peer", run_id="second", expect_epoch=1)
    elif action == "renew":
        response = _c(other, **key, head_sha=SHA_A, lease_token=token)
    else:
        response = _r(other, token, **key)
    assert response.status_code == 409
    assert "history" in response.json()["detail"] and token not in response.text
    assert not reader._db.in_transaction
    assert reader._db.execute("SELECT * FROM work_leases").fetchall() == before
    assert reader._db.execute("SELECT * FROM work_lease_log ORDER BY id").fetchall() == history


def test_old_work_log_gains_deadlines_only_on_new_grants(tmp_path: Path) -> None:
    client, original, _ = _world(tmp_path)
    first = _c(client).json()
    old_log = original.work_lease_log("Runner_Dashboard", "issue", 5278)
    if "grant_expires_at" in {r[1] for r in original._db.execute("PRAGMA table_info(work_lease_log)")}:
        original._db.execute("ALTER TABLE work_lease_log DROP COLUMN grant_expires_at")
    original._db.close()

    client, upgraded, clock = _world(tmp_path)
    renewed = _c(client, lease_token=first["lease_token"], ttl_sec=60).json()
    assert renewed["epoch"] == 1
    clock[0] = first["expires_at"]
    assert _c(client, run_id="second", expect_epoch=1).status_code == 409
    clock[0] = renewed["expires_at"]
    second = _c(client, run_id="second", expect_epoch=1).json()
    assert second["epoch"] == 2
    history = upgraded.work_lease_log("Runner_Dashboard", "issue", 5278)
    assert history[:1] == old_log and all(row.keys() == old_log[0].keys() for row in history)
    deadlines = upgraded._db.execute("SELECT grant_expires_at FROM work_lease_log ORDER BY id").fetchall()
    assert deadlines == [(None,), (renewed["expires_at"],), (None,), (None,), (second["expires_at"],)]


@pytest.mark.parametrize("action", ["first", "renew", "reclaim", "release"])
def test_work_decision_uses_clock_after_history_lookup(tmp_path: Path, action: str) -> None:
    """The previous grant reaches its exact deadline while the writer reads history."""
    client, svc, clock = _world(tmp_path)
    previous = _c(client).json() if action != "first" else {}
    clock[0] += 29

    def delay(sql: str) -> None:
        if sql.startswith("SELECT") and "FROM work_lease_log" in sql:
            clock[0] += 1

    svc._db.set_trace_callback(delay)
    try:
        if action == "release":
            assert _r(client, previous["lease_token"]).status_code == 204
        elif action == "renew":
            refused = _c(client, lease_token=previous["lease_token"])
            assert refused.status_code == 409 and "lease_expired" in refused.json()["detail"]
            assert svc.list_leases() == []
        else:
            minted = _c(client, run_id="next")
            assert minted.status_code == 200, minted.text
            assert minted.json()["epoch"] == (2 if previous else 1)
            assert minted.json()["expires_at"] == clock[0] + 30
    finally:
        svc._db.set_trace_callback(None)
    assert svc.work_lease_log("Runner_Dashboard", "issue", 5278)[-1]["at"] == clock[0]
    assert svc.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278) == []


@pytest.mark.parametrize("origin", ["baseline", "minted"])
def test_independent_case_histories_refuse_and_log_without_picking_a_holder(tmp_path: Path, origin: str) -> None:
    db = tmp_path / "le.sqlite3"
    _seed_legacy_lease(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO work_leases SELECT lower(repo),item_type,item_number,'other','b','rival',"
            "ttl_sec,expires_at,claimed_at FROM work_leases"
        )
    conn.close()
    client, svc, _ = _world(tmp_path)
    if origin == "minted":
        svc._db.execute("UPDATE work_lease_log SET event='minted', reason='fresh'")
    key = ("Runner_Dashboard", "issue", 77)
    before = svc.list_leases()
    assert len(before) == 2
    assert [row["event"] for row in svc.work_lease_log(*key)] == [origin, origin]
    for response in (
        _c(client, repo="RUNNER_DASHBOARD", item_number=77),
        _c(client, item_number=77, lease_token="old"),
        _r(client, "old", repo="runner_dashboard", item_number=77),
    ):
        assert response.status_code == 409
        assert "ambiguous_repo" in response.json()["detail"]
    assert svc.list_leases() == before
    history = svc.work_lease_log(*key)
    assert [(row["outcome"], row["reason"]) for row in history[2:]] == [("rejected", "ambiguous_repo")] * 3
    assert svc.verify_work_lease_lineage(*key) == ["ambiguous_repo"]

    # Damage the later spelling. No rejection may be appended before both streams pass.
    svc._db.execute("UPDATE work_lease_log SET outcome='ACCEPTED' WHERE repo='runner_dashboard' AND epoch=1")
    damaged = svc.work_lease_log(*key)
    with pytest.raises(LeaseConflictError, match="history"):
        svc.claim(_b(item_number=77))
    assert svc.work_lease_log(*key) == damaged


@pytest.mark.parametrize("action", ["claim", "renew", "release"])
def test_restored_alias_cannot_log_an_ambiguous_refusal(tmp_path: Path, action: str) -> None:
    client, svc, _ = _world(tmp_path)
    token = _c(client).json()["lease_token"]
    svc._db.execute("CREATE TEMP TABLE snapshot AS SELECT * FROM work_leases")
    assert _r(client, token).status_code == 204
    assert _c(client, run_id="next").json()["epoch"] == 2
    # Restore the old holder alongside an independent legacy spelling.
    svc._db.execute("INSERT OR REPLACE INTO work_leases SELECT * FROM snapshot")
    svc._db.execute("UPDATE snapshot SET repo='runner_dashboard', holder='other', run_id='rival'")
    svc._db.execute("INSERT INTO work_leases SELECT * FROM snapshot")
    _assert_history_conflict(client, svc, token, action)


@pytest.mark.parametrize("action", ["claim", "renew", "release"])
def test_baseline_cannot_follow_a_rejection(tmp_path: Path, action: str) -> None:
    client, svc, _ = _world(tmp_path)
    assert _c(client, expect_epoch=1).status_code == 409
    # A first mint is legal after a rejection. A migration can only seed an empty history.
    token = _c(client).json()["lease_token"]
    key = ("Runner_Dashboard", "issue", 5278)
    assert svc.verify_work_lease_lineage(*key) == []
    svc._db.execute("UPDATE work_lease_log SET event='baseline', reason='pre_upgrade' WHERE event='minted'")
    assert "invalid baseline at decision 2" in svc.verify_work_lease_lineage(*key)
    _assert_history_conflict(client, svc, token, action)


def _assert_history_conflict(client: TestClient, svc: LaneExitService, token: str, action: str) -> None:
    key = ("RUNNER_DASHBOARD", "issue", 5278)
    before = svc._db.execute("SELECT * FROM work_leases ORDER BY repo").fetchall()
    history = svc.work_lease_log(*key)

    if action == "release":
        response = _r(client, token, repo=key[0])
    elif action == "renew":
        response = _c(client, lease_token=token, repo=key[0])
    else:
        response = _c(client, run_id="third", repo=key[0])

    assert response.status_code == 409
    assert svc.work_lease_log(*key) == history
    assert "history" in response.json()["detail"]
    assert svc._db.execute("SELECT * FROM work_leases ORDER BY repo").fetchall() == before
