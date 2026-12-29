"""A damaged SQLite epoch must never confer work lease authority (#5565)."""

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
    held = {**CLAIM, "lease_token": token, "expect_epoch": MAX_EPOCH}
    assert service.claim(held)["epoch"] == MAX_EPOCH
    if expired:
        service._db.execute("UPDATE work_leases SET expires_at=99")
    else:
        service.release(held)
    before = service._db.execute("SELECT * FROM work_leases").fetchone()
    history = service.work_lease_log(*KEY)
    with pytest.raises(LeaseConflictError, match="epoch"):
        service.claim({**CLAIM, "run_id": "two", "expect_epoch": MAX_EPOCH})
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchone() == before
    assert service.work_lease_log(*KEY) == history


@pytest.mark.parametrize("state", ["reserved", "released ", "", b"active"])
@pytest.mark.parametrize("action", ["takeover", "renew", "release", "list"])
def test_unknown_state_cannot_confer_authority(service: LaneExitService, state: object, action: str) -> None:
    token = service.claim(CLAIM)["lease_token"]
    service._db.execute("UPDATE work_leases SET state=?", (state,))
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
    service._db.execute("UPDATE work_leases SET state='unsupported', expires_at=99")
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
    service._db.execute("UPDATE work_leases SET state='unknown', lease_token=''")
    with pytest.raises(LeaseConflictError, match="state"):
        service._init_work_leases()
    assert not service._db.in_transaction
    assert service._db.execute("SELECT state, lease_token FROM work_leases").fetchone() == ("unknown", "")
    assert not service._db.execute("SELECT 1 FROM sqlite_master WHERE name='work_lease_log'").fetchone()


@pytest.mark.parametrize("bad", [float("-inf"), float("inf"), "broken", "2020-01-01", b"99"])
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
        service._db.execute("UPDATE work_leases SET expires_at=1e31")
    before = service._db.execute("SELECT * FROM work_leases").fetchall()
    history = service.work_lease_log(*KEY)
    service._clock = lambda: now
    with pytest.raises(LeaseConflictError, match="clock|deadline"):
        service.claim(payload)
    assert not service._db.in_transaction
    assert service._db.execute("SELECT * FROM work_leases").fetchall() == before
    assert service.work_lease_log(*KEY) == history


def test_exact_deadline_still_allows_reclaim(service: LaneExitService) -> None:
    first = service.claim(CLAIM)
    service._clock = lambda: first["expires_at"]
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
