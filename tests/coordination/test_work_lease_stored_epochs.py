"""A damaged SQLite epoch must never confer work lease authority (#5565)."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lane_exit import LaneExitConfig, LaneExitService, LeaseConflictError, get_service, router

KEY = ("Project", "issue", 42)
CLAIM = dict(
    repo="Project", item_type="issue", item_number=42, holder="agent", lane_id="lane", run_id="one", ttl_sec=30
)
MAX_EPOCH = 2**63 - 1
pytestmark = pytest.mark.unit


@pytest.fixture
def service(tmp_path: Path) -> Iterator[LaneExitService]:
    store = LaneExitService(tmp_path / "work.db", config=LaneExitConfig("test", "", ""), clock=lambda: 100.0)
    try:
        yield store
    finally:
        store._db.close()


@pytest.mark.parametrize("bad", [1.5, "broken", b"1", float("inf"), 0, -1])
@pytest.mark.parametrize("action", ["list", "renew", "release", "reject", "expired", "released"])
def test_invalid_stored_epoch_refuses_operation(service: LaneExitService, bad: object, action: str) -> None:
    token = service.claim(CLAIM)["lease_token"]
    release = {**CLAIM, "lease_token": token}
    if action == "released":
        service.release(release)
    if action == "expired":
        service._db.execute("UPDATE work_leases SET expires_at=99")
    service._db.execute("UPDATE work_leases SET epoch=?", (bad,))
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    history = service.work_lease_log(*KEY)

    with pytest.raises(LeaseConflictError, match="epoch"):
        if action == "list":
            service.list_leases()
        elif action == "renew":
            service.claim({**release, "expect_epoch": 1})
        elif action in {"release", "reject"}:
            service.release(release if action == "release" else {**release, "lease_token": "wrong"})
        else:
            service.claim({**CLAIM, "run_id": "two"})

    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert service.work_lease_log(*KEY) == history
    assert "invalid live epoch" in service.verify_work_lease_lineage(*KEY)


def test_corrupt_epoch_never_published_as_a_live_lease(service: LaneExitService) -> None:
    app = FastAPI()
    app.dependency_overrides[get_service] = lambda: service
    app.include_router(router)
    service.claim(CLAIM)
    service._db.execute("UPDATE work_leases SET epoch=1.5")
    with TestClient(app) as client:
        response = client.get("/api/coordination/leases", headers={"Authorization": "Bearer test"})
    assert response.status_code == 409
    assert "epoch" in response.json()["detail"]


def test_no_truncated_migration_baseline(service: LaneExitService) -> None:
    service.claim(CLAIM)
    service._db.execute("DROP TABLE work_lease_log")
    service._db.execute("UPDATE work_leases SET epoch=1.5, lease_token=''")
    with pytest.raises(LeaseConflictError, match="epoch"):
        service._init_work_leases()
    assert not service._db.in_transaction
    assert service._db.execute("SELECT epoch, lease_token FROM work_leases").fetchone() == (1.5, "")
    assert not service._db.execute("SELECT 1 FROM sqlite_master WHERE name='work_lease_log'").fetchone()


@pytest.mark.parametrize("expired", [True, False])
def test_final_epoch_remains_usable_but_has_no_successor(service: LaneExitService, expired: bool) -> None:
    token = service.claim(CLAIM)["lease_token"]
    service._db.execute("UPDATE work_leases SET epoch=?", (MAX_EPOCH,))
    service._db.execute("UPDATE work_lease_log SET event='baseline', epoch=?, prev_epoch=?", (MAX_EPOCH, MAX_EPOCH - 1))
    assert service.verify_work_lease_lineage(*KEY) == []
    held = {**CLAIM, "lease_token": token, "expect_epoch": MAX_EPOCH}
    renewed = service.claim(held)
    assert renewed["epoch"] == MAX_EPOCH
    if expired:
        # Exercise exhaustion at the real expiry without corrupting the grant.
        deadline = renewed["expires_at"]
        assert isinstance(deadline, float)
        service._clock = lambda: deadline
    else:
        service.release(held)
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    history = service.work_lease_log(*KEY)
    with pytest.raises(LeaseConflictError, match="epoch"):
        service.claim({**CLAIM, "run_id": "two", "expect_epoch": MAX_EPOCH})
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert service.work_lease_log(*KEY) == history


def _damage_state(service: LaneExitService, state: object, repo: str = "Project") -> None:
    # Simulate a legacy database without the new column constraint.
    service._db.execute("PRAGMA ignore_check_constraints=ON")
    try:
        service._db.execute("UPDATE work_leases SET state=? WHERE repo=?", (state, repo))
    finally:
        service._db.execute("PRAGMA ignore_check_constraints=OFF")


@pytest.mark.parametrize("state", ["reserved", "released ", "", b"active"])
@pytest.mark.parametrize("action", ["takeover", "renew", "release", "list"])
def test_unknown_state_cannot_confer_authority(service: LaneExitService, state: object, action: str) -> None:
    token = service.claim(CLAIM)["lease_token"]
    _damage_state(service, state)
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    history = service.work_lease_log(*KEY)
    held = {**CLAIM, "lease_token": token}

    with pytest.raises(LeaseConflictError, match="state"):
        if action == "takeover":
            service.claim({**CLAIM, "run_id": "two", "holder": "other", "expect_epoch": 1})
        elif action == "renew":
            service.claim(held)
        elif action == "release":
            service.release(held)
        else:
            service.list_leases()

    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert service.work_lease_log(*KEY) == history
    assert "work lease row state mismatch epoch=1" in service.verify_work_lease_lineage(*KEY)


def test_unknown_state_blocks_only_lists_including_that_repo(service: LaneExitService) -> None:
    service.claim(CLAIM)
    _damage_state(service, "unsupported")
    service._db.execute("UPDATE work_leases SET expires_at=99")
    service.claim({**CLAIM, "repo": "Other"})
    app = FastAPI()
    app.dependency_overrides[get_service] = lambda: service
    app.include_router(router)
    with TestClient(app, headers={"Authorization": "Bearer test"}) as client:
        url = "/api/coordination/leases"
        healthy = client.get(url, params={"repo": "OTHER"})
        assert [row["repo"] for row in healthy.json()["leases"]] == ["Other"]
        for params in ({"repo": "project"}, {}):
            response = client.get(url, params=params)
            assert response.status_code == 409
            assert "state" in response.json()["detail"]


def test_unknown_state_rolls_back_migration_baseline(service: LaneExitService) -> None:
    service.claim(CLAIM)
    service._db.execute("DROP TABLE work_lease_log")
    _damage_state(service, "unknown")
    service._db.execute("UPDATE work_leases SET lease_token=''")
    with pytest.raises(LeaseConflictError, match="state"):
        service._init_work_leases()
    assert not service._db.in_transaction
    assert service._db.execute("SELECT state, lease_token FROM work_leases").fetchone() == ("unknown", "")
    assert not service._db.execute("SELECT 1 FROM sqlite_master WHERE name='work_lease_log'").fetchone()


@pytest.mark.parametrize("bad", [float("-inf"), float("inf"), 1e31, "broken", "2020-01-01", b"99"])
def test_bad_deadline_is_neither_vacancy_nor_renewable(service: LaneExitService, bad: object) -> None:
    token = service.claim(CLAIM)["lease_token"]
    service._db.execute("UPDATE work_leases SET expires_at=?", (bad,))
    service.claim({**CLAIM, "repo": "Other"})
    before = service._db.execute("SELECT * FROM work_leases ORDER BY repo").fetchall()
    history = service.work_lease_log(*KEY)
    app = FastAPI()
    app.dependency_overrides[get_service] = lambda: service
    app.include_router(router)
    url = "/api/coordination/leases"
    with TestClient(app, headers={"Authorization": "Bearer test"}, raise_server_exceptions=False) as client:
        assert [r["repo"] for r in client.get(url, params={"repo": "other"}).json()["leases"]] == ["Other"]
        release = dict(repo="Project", item_type="issue", item_number=42, holder="agent", lease_token=token)
        responses = (
            client.get(url),
            client.get(url, params={"repo": "PROJECT"}),
            client.post(url + "/claim", json={**CLAIM, "run_id": "two", "expect_epoch": 1}),
            client.post(url + "/claim", json={**CLAIM, "lease_token": token}),
            client.post(url + "/release", json=release),
        )
        assert [r.status_code for r in responses] == [409] * len(responses)
        assert all("expires_at" in r.json()["detail"] for r in responses)
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases ORDER BY repo").fetchall() == before
    assert service.work_lease_log(*KEY) == history


@pytest.mark.parametrize("bad", [-1, 32_535_216_000, "NaN", b"1", float("inf")])
@pytest.mark.parametrize("field", ["expires_at", "started_at", "claimed_at"])
def test_corrupt_work_time_blocks_listing_and_replacement(service: LaneExitService, field: str, bad: object) -> None:
    service.claim(CLAIM)
    service._db.execute(f"UPDATE work_leases SET {field}=?", (bad,))
    before = service._db.execute("SELECT * FROM work_leases").fetchall()
    history = service.work_lease_log(*KEY)
    with pytest.raises(LeaseConflictError, match=field):
        service.list_leases()
    with pytest.raises(LeaseConflictError, match=field):
        service.claim({**CLAIM, "run_id": "two"})
    assert service._db.execute("SELECT * FROM work_leases").fetchall() == before
    assert service.work_lease_log(*KEY) == history


def test_work_deadline_crossing_utc_limit_never_persists(service: LaneExitService) -> None:
    service._clock = lambda: 32_535_215_999.0
    with pytest.raises(LeaseConflictError, match="deadline"):
        service.claim(CLAIM)
    assert not service.work_lease_log(*KEY)
    assert service.list_leases() == []


@pytest.mark.parametrize("field", ["claimed_at", "started_at", "expires_at"])
def test_invalid_time_blocks_token_repair_with_existing_log(service: LaneExitService, field: str) -> None:
    service.claim(CLAIM)
    service._db.execute(f"UPDATE work_leases SET {field}=1e12, lease_token=''")
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    with pytest.raises(LeaseConflictError, match=field):
        service._init_work_leases()
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before


def test_invalid_deadline_rolls_back_legacy_migration(service: LaneExitService) -> None:
    service.claim(CLAIM)
    service._db.execute("DROP TABLE work_lease_log")
    service._db.execute("UPDATE work_leases SET expires_at='broken', lease_token=''")
    with pytest.raises(LeaseConflictError, match="expires_at"):
        service._init_work_leases()
    assert not service._db.in_transaction
    assert service._db.execute("SELECT expires_at, lease_token FROM work_leases").fetchone() == ("broken", "")
    assert not service._db.execute("SELECT 1 FROM sqlite_master WHERE name='work_lease_log'").fetchone()


@pytest.mark.parametrize(
    "now", [float("nan"), float("inf"), float("-inf"), 1e30, True, pytest.param(10**400, id="huge-int")]
)
@pytest.mark.parametrize("renew", [False, True])
def test_clock_must_produce_a_future_deadline(service: LaneExitService, now: float, renew: bool) -> None:
    payload = dict(CLAIM)
    if renew:
        payload["lease_token"] = service.claim(CLAIM)["lease_token"]
    before = service._db.execute("SELECT * FROM work_leases").fetchall()
    history = service.work_lease_log(*KEY)
    service._clock = lambda: now
    with pytest.raises(LeaseConflictError, match="clock"):
        service.claim(payload)
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchall() == before
    assert service.work_lease_log(*KEY) == history


def test_exact_deadline_still_allows_reclaim(service: LaneExitService) -> None:
    first = service.claim(CLAIM)
    deadline = first["expires_at"]
    assert isinstance(deadline, float)
    service._clock = lambda: deadline
    assert service.list_leases() == []
    second = service.claim({**CLAIM, "run_id": "two", "expect_epoch": 1})
    assert second["epoch"] == 2
    assert second["lease_token"] != first["lease_token"]
    assert service.verify_work_lease_lineage(*KEY) == []


@pytest.mark.parametrize("action", ["list", "release"])
def test_unusable_clock_never_hides_or_closes_live_work(service: LaneExitService, action: str) -> None:
    token = service.claim(CLAIM)["lease_token"]
    history = service.work_lease_log(*KEY)
    service._clock = lambda: float("inf")
    with pytest.raises(LeaseConflictError, match="clock"):
        if action == "list":
            service.list_leases()
        else:
            service.release({**CLAIM, "lease_token": token})
    assert not service._db.in_transaction
    assert service._db.execute("SELECT state FROM work_leases").fetchone() == ("active",)
    assert service.work_lease_log(*KEY) == history


@pytest.mark.parametrize("state", ["unknown", "active ", b"released"])
def test_new_state_column_rejects_bad_writes(service: LaneExitService, state: object) -> None:
    service.claim(CLAIM)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        service._db.execute("UPDATE work_leases SET state=?", (state,))
    assert service.verify_work_lease_lineage(*KEY) == []


@pytest.mark.parametrize("existing_log", [True, False])
def test_validate_all_states_before_backfilling_any_token(service: LaneExitService, existing_log: bool) -> None:
    service.claim(CLAIM)
    service.claim({**CLAIM, "repo": "Other"})
    service._db.execute("UPDATE work_leases SET lease_token='' WHERE repo='Project'")
    _damage_state(service, "unknown", "Other")
    if not existing_log:
        service._db.execute("DROP TABLE work_lease_log")
    before = service._db.execute("SELECT * FROM work_leases").fetchall()
    trace: list[str] = []
    service._db.set_trace_callback(trace.append)
    try:
        with pytest.raises(LeaseConflictError, match="state"):
            service._init_work_leases()
    finally:
        service._db.set_trace_callback(None)
    assert not any(sql.upper().startswith("UPDATE WORK_LEASES") for sql in trace)
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchall() == before


@pytest.mark.parametrize("repo", ["Project", "project", "PROJECT"])
@pytest.mark.parametrize("action", ["claim", "renew", "release"])
@pytest.mark.parametrize("field", ["state", "epoch"])
def test_bad_alias_precedes_ambiguity_without_logging(
    service: LaneExitService, repo: str, action: str, field: str
) -> None:
    token = service.claim(CLAIM)["lease_token"]
    for alias in ("project", "PROJECT"):
        service._db.execute(
            "INSERT INTO work_leases (repo,item_type,item_number,holder,lane_id,run_id,ttl_sec,expires_at,claimed_at) "
            "VALUES (?, 'issue',42,'other','lane','two',30,130,100)",
            (alias,),
        )
    if field == "epoch":
        service._db.execute("UPDATE work_leases SET epoch=1.5 WHERE repo=?", (repo,))
    else:
        _damage_state(service, "unknown", repo)
    before = service._db.execute("SELECT * FROM work_leases").fetchall()
    history = service.work_lease_log(*KEY)
    with pytest.raises(LeaseConflictError) as exc:
        if action == "claim":
            service.claim(CLAIM)
        elif action == "renew":
            service.claim({**CLAIM, "lease_token": token})
        else:
            service.release({**CLAIM, "lease_token": token})
    assert service.work_lease_log(*KEY) == history
    assert service._db.execute("SELECT * FROM work_leases").fetchall() == before
    assert not service._db.in_transaction
    assert field in str(exc.value)


@pytest.mark.parametrize("history", ["missing", "different_epoch", "capped"])
def test_invalid_state_is_independent_of_history(service: LaneExitService, history: str) -> None:
    service.claim(CLAIM)
    _damage_state(service, b"active")
    if history == "missing":
        service._db.execute("DELETE FROM work_lease_log")
    elif history == "different_epoch":
        service._db.execute("UPDATE work_leases SET epoch=2")
    else:
        service._db.execute(
            "WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<100000) "
            "INSERT INTO work_lease_log (repo,item_type,item_number,event,outcome,epoch,at) "
            "SELECT 'Project','issue',42,'held','rejected',1,100 FROM n"
        )
    errors = service.verify_work_lease_lineage(*KEY)
    assert any("state" in error for error in errors)
    assert any(("exceeded" if history == "capped" else "!= logged") in error for error in errors)


def test_state_requires_exact_text_type(service: LaneExitService) -> None:
    class Alias(str):
        pass

    service.claim(CLAIM)

    def convert(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> tuple[object, ...]:
        return tuple(Alias(str(v)) if col[0] == "state" else v for col, v in zip(cursor.description, row, strict=True))

    service._db.row_factory = convert
    with pytest.raises(LeaseConflictError, match="state"):
        service.list_leases()
    assert any("state" in error for error in service.verify_work_lease_lineage(*KEY))


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE work_leases SET epoch=2",
        "UPDATE work_leases SET state='released'",
        "UPDATE work_leases SET holder='other'",
        "UPDATE work_leases SET lane_id='other'",
        "UPDATE work_leases SET run_id='other'",
        "UPDATE work_leases SET head_sha='other'",
        "DELETE FROM work_lease_log",
        "UPDATE work_lease_log SET event='abandoned'",
        "UPDATE work_lease_log SET event='unrecognized'",
        "UPDATE work_lease_log SET epoch=1.5",
    ],
)
def test_work_lease_writer_requires_consistent_history(service: LaneExitService, damage: str) -> None:
    token = service.claim(CLAIM)["lease_token"]
    held = {**CLAIM, "lease_token": token}
    assert service.claim(held)["epoch"] == 1
    with pytest.raises(LeaseConflictError, match="held"):
        service.claim({**CLAIM, "holder": "other"})
    service._db.execute(damage)
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    history = service.work_lease_log(*KEY)
    with pytest.raises(LeaseConflictError, match="history|epoch"):
        service.release(held)
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert service.work_lease_log(*KEY) == history


def _forge_latest_mint(service: LaneExitService) -> str:
    """Restore the epoch-1 row after epoch 2 was minted, with a forged late mint on top."""
    token = service.claim(CLAIM)["lease_token"]
    assert isinstance(token, str)
    service._db.execute("CREATE TEMP TABLE snapshot AS SELECT * FROM work_leases")
    service.release({**CLAIM, "lease_token": token})
    service.claim({**CLAIM, "run_id": "two"})
    return token


@pytest.mark.parametrize("corrupt_outcome", [False, True])
def test_reordered_log_cannot_restore_superseded_lease(service: LaneExitService, corrupt_outcome: bool) -> None:
    token = _forge_latest_mint(service)
    if corrupt_outcome:
        # A BINARY outcome='accepted' filter silently drops this epoch-2 decision.
        service._db.execute("UPDATE work_lease_log SET outcome='ACCEPTED' WHERE event='minted' AND epoch=2")
    service._db.execute(
        "INSERT INTO work_lease_log (repo,item_type,item_number,event,outcome,epoch,prev_epoch,"
        "holder,lane_id,run_id,head_sha,reason,at) SELECT repo,item_type,item_number,'minted','accepted',"
        "epoch,prev_epoch,holder,lane_id,run_id,head_sha,reason,at FROM work_lease_log "
        "WHERE event='minted' AND outcome='accepted' ORDER BY id LIMIT 1"
    )
    service._db.execute("INSERT OR REPLACE INTO work_leases SELECT * FROM snapshot")
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    history = service.work_lease_log(*KEY)
    with pytest.raises(LeaseConflictError, match="history"):
        service.claim({**CLAIM, "lease_token": token})
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert service.work_lease_log(*KEY) == history


def test_duplicate_mint_in_partial_log_cannot_authorize_renewal(service: LaneExitService) -> None:
    token = service.claim(CLAIM)["lease_token"]
    service._db.execute(
        "INSERT INTO work_lease_log (repo,item_type,item_number,event,outcome,epoch,prev_epoch,"
        "holder,lane_id,run_id,head_sha,reason,at) SELECT repo,item_type,item_number,event,outcome,epoch,"
        "prev_epoch,holder,lane_id,run_id,head_sha,reason,at FROM work_lease_log ORDER BY id LIMIT 1"
    )
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    history = service.work_lease_log(*KEY)
    with pytest.raises(LeaseConflictError, match="history"):
        service.claim({**CLAIM, "lease_token": token})
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert service.work_lease_log(*KEY) == history


def test_ambiguous_alias_must_not_mutate_log_before_history_check(service: LaneExitService) -> None:
    service.claim(CLAIM)
    service._db.execute(
        "INSERT INTO work_leases (repo,item_type,item_number,holder,lane_id,run_id,ttl_sec,expires_at,"
        "claimed_at,started_at,lease_token) VALUES ('project','issue',42,'other','lane','rival',30,130,100,100,'x')"
    )
    service._db.execute("UPDATE work_lease_log SET outcome='ACCEPTED'")
    history = service.work_lease_log(*KEY)
    with pytest.raises(LeaseConflictError, match="history"):
        service.claim(CLAIM)
    assert not service._db.in_transaction
    assert service.work_lease_log(*KEY) == history


@pytest.mark.parametrize("event", ["released", "renewed"])
def test_rejected_outcome_cannot_hide_an_accepted_decision(service: LaneExitService, event: str) -> None:
    token = service.claim(CLAIM)["lease_token"]
    held = {**CLAIM, "lease_token": token}
    service._db.execute("CREATE TEMP TABLE snapshot AS SELECT * FROM work_leases")
    if event == "released":
        service.release(held)
    else:
        service._clock = lambda: 101.0
        service.claim(held)
    service._db.execute("UPDATE work_lease_log SET outcome='rejected' WHERE event=?", (event,))
    service._db.execute("INSERT OR REPLACE INTO work_leases SELECT * FROM snapshot")
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    history = service.work_lease_log(*KEY)

    with pytest.raises(LeaseConflictError, match="history"):
        service.claim(held)

    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert service.work_lease_log(*KEY) == history


def test_audit_limit_cannot_lock_a_healthy_lease(service: LaneExitService) -> None:
    token = service.claim(CLAIM)["lease_token"]
    service._db.execute(
        "WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<100000) "
        "INSERT INTO work_lease_log (repo,item_type,item_number,event,outcome,epoch,holder,lane_id,run_id,reason,at) "
        "SELECT 'Project','issue',42,'held','rejected',1,'other','lane','two','held',100 FROM seq"
    )
    service.release({**CLAIM, "lease_token": token})
    assert service.work_lease_log(*KEY, limit=1)[0]["event"] == "released"
