"""TDD contract tests for shared work-lease table, epoch CAS, and claim log (#5278)."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import lane_exit
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lane_exit import ContractError, LaneExitConfig, LaneExitService, LeaseConflictError, get_service

TOKEN = "test-bearer-token"  # pragma: allowlist secret
SECRET = "test-webhook-secret"  # pragma: allowlist secret
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
SHA_A = "a" * 40
SHA_B = "b" * 40


class Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


def _config() -> LaneExitConfig:
    return LaneExitConfig(
        bearer_token=TOKEN,
        webhook_url="http://127.0.0.1:9/openbot",
        webhook_secret=SECRET,
        enabled=True,
        shadow_mode=False,
        debounce_s=0.0,
    )


def _world(tmp_path: Path, db_name: str = "lane_exit.sqlite3") -> tuple[TestClient, LaneExitService, Clock]:
    clock = Clock()
    service = LaneExitService(tmp_path / db_name, config=_config(), clock=clock, sender=lambda *_a: 202)
    app = FastAPI()
    app.dependency_overrides[get_service] = lambda: service
    app.include_router(lane_exit.router)
    return TestClient(app), service, clock


def _claim_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "repo": "Runner_Dashboard",
        "item_type": "issue",
        "item_number": 5278,
        "holder": "cursor",
        "lane_id": "lane-a",
        "run_id": "run-1",
        "ttl_sec": 30,
    }
    body.update(overrides)
    return body


def test_late_release_after_expiry_cannot_free_a_newer_lease(tmp_path: Path) -> None:
    """Panel th_9ebcc1173f3a red test 1: stale release cannot free a reclaimed epoch."""
    client, _service, clock = _world(tmp_path)
    first = client.post("/api/coordination/leases/claim", json=_claim_body(), headers=HEADERS)
    assert first.status_code == 200
    body1 = first.json()
    assert body1["epoch"] == 1
    assert isinstance(body1["lease_token"], str) and body1["lease_token"]

    clock.t += 31
    second = client.post(
        "/api/coordination/leases/claim",
        json=_claim_body(lane_id="lane-b", run_id="run-2"),
        headers=HEADERS,
    )
    assert second.status_code == 200
    body2 = second.json()
    assert body2["epoch"] == 2
    assert body2["lease_token"] != body1["lease_token"]

    no_tok = client.post(
        "/api/coordination/leases/release",
        json={"repo": "Runner_Dashboard", "item_type": "issue", "item_number": 5278, "holder": "cursor"},
        headers=HEADERS,
    )
    assert no_tok.status_code == 422

    stale = client.post(
        "/api/coordination/leases/release",
        json={
            "repo": "Runner_Dashboard",
            "item_type": "issue",
            "item_number": 5278,
            "holder": "cursor",
            "lease_token": body1["lease_token"],
        },
        headers=HEADERS,
    )
    assert stale.status_code == 409
    assert "stale_token" in stale.json()["detail"]

    third = client.post(
        "/api/coordination/leases/claim",
        json=_claim_body(holder="claude", lane_id="lane-c", run_id="run-3"),
        headers=HEADERS,
    )
    assert third.status_code == 409
    assert "cursor" in third.json()["detail"] and "epoch=2" in third.json()["detail"]


def test_two_lanes_of_one_holder_cannot_both_claim_a_live_lease(tmp_path: Path) -> None:
    """Panel th_9ebcc1173f3a red test 2: second lane of same holder gets 409."""
    client, _service, _clock = _world(tmp_path)
    first = client.post("/api/coordination/leases/claim", json=_claim_body(), headers=HEADERS)
    assert first.status_code == 200
    second = client.post(
        "/api/coordination/leases/claim",
        json=_claim_body(lane_id="lane-b", run_id="run-2"),
        headers=HEADERS,
    )
    assert second.status_code == 409
    assert "held" in second.json()["detail"]
    metrics = client.get("/api/coordination/lane-exit/metrics", headers=HEADERS).json()
    assert metrics["claim_collisions"] == 1


def test_two_hosts_racing_for_same_pr_produce_exactly_one_claim(tmp_path: Path) -> None:
    """Two independent host instances on one shared DB produce exactly one winner."""
    db_path = tmp_path / "shared.sqlite3"
    clock = Clock()
    host_a = LaneExitService(db_path, config=_config(), clock=clock, sender=lambda *_a: 202)
    host_b = LaneExitService(db_path, config=_config(), clock=clock, sender=lambda *_a: 202)
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, int | str]] = []

    def compete(svc: LaneExitService, holder: str, run_id: str) -> None:
        barrier.wait(2)
        try:
            res = svc.claim(
                _claim_body(
                    item_type="pr",
                    item_number=99,
                    holder=holder,
                    lane_id=f"lane-{holder}",
                    run_id=run_id,
                    head_sha=SHA_A,
                    expect_epoch=0,
                )
            )
            outcomes.append(("win", int(res["epoch"])))
        except LeaseConflictError:
            outcomes.append(("conflict", 409))

    threads = [
        threading.Thread(target=compete, args=(host_a, "host-a", "run-a")),
        threading.Thread(target=compete, args=(host_b, "host-b", "run-b")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    assert sorted(outcomes) == [("conflict", 409), ("win", 1)]
    log = host_a.work_lease_log("Runner_Dashboard", "pr", 99)
    assert sum(1 for row in log if row["event"] == "minted" and row["outcome"] == "accepted") == 1
    assert host_a.verify_work_lease_lineage("Runner_Dashboard", "pr", 99) == []


def test_stale_read_expect_epoch_and_release_epoch_monotonicity(tmp_path: Path) -> None:
    """Release never deletes rows; stale expect_epoch and reused run_id cannot claim."""
    client, service, clock = _world(tmp_path)
    first = client.post("/api/coordination/leases/claim", json=_claim_body(expect_epoch=0), headers=HEADERS).json()
    assert first["epoch"] == 1
    listed = client.get("/api/coordination/leases", params={"repo": "Runner_Dashboard"}, headers=HEADERS).json()
    assert listed["leases"][0]["epoch"] == 1
    assert listed["leases"][0]["state"] == "active"
    assert listed["leases"][0]["started_at"] == first["started_at"]
    assert "lease_token" not in listed["leases"][0]

    stale_cas = client.post(
        "/api/coordination/leases/claim",
        json=_claim_body(holder="claude", lane_id="lane-b", run_id="run-2", expect_epoch=0),
        headers=HEADERS,
    )
    assert stale_cas.status_code == 409
    assert "stale_read" in stale_cas.json()["detail"]

    rel = client.post(
        "/api/coordination/leases/release",
        json={
            "repo": "Runner_Dashboard",
            "item_type": "issue",
            "item_number": 5278,
            "holder": "cursor",
            "lease_token": first["lease_token"],
        },
        headers=HEADERS,
    )
    assert rel.status_code == 204
    reclaimed = client.post(
        "/api/coordination/leases/claim",
        json=_claim_body(holder="claude", lane_id="lane-b", run_id="run-2", expect_epoch=1),
        headers=HEADERS,
    )
    assert reclaimed.status_code == 200
    assert reclaimed.json()["epoch"] == 2

    # Expired old holder cannot renew with its old run_id or stale token.
    clock.t += 31
    late_renew = client.post(
        "/api/coordination/leases/claim",
        json=_claim_body(
            holder="claude", lane_id="lane-b", run_id="run-2", lease_token=reclaimed.json()["lease_token"]
        ),
        headers=HEADERS,
    )
    assert late_renew.status_code == 409
    assert service.verify_work_lease_lineage("Runner_Dashboard", "issue", 5278) == []


def test_issue_and_pr_key_spaces_head_sha_dbc_and_forgery(tmp_path: Path) -> None:
    """Issue/PR keys are independent, PR head_sha is exact 40-hex, forged log is detected."""
    client, service, clock = _world(tmp_path)
    issue_res = client.post("/api/coordination/leases/claim", json=_claim_body(item_number=42), headers=HEADERS)
    pr_res = client.post(
        "/api/coordination/leases/claim",
        json=_claim_body(item_type="pr", item_number=42, run_id="run-pr-1", head_sha=SHA_A),
        headers=HEADERS,
    )
    assert issue_res.status_code == 200 and pr_res.status_code == 200
    assert issue_res.json()["epoch"] == 1 and pr_res.json()["epoch"] == 1

    # Short/malformed head_sha and non-int expect_epoch fail DbC (422) without writing.
    assert (
        client.post(
            "/api/coordination/leases/claim",
            json=_claim_body(item_type="pr", item_number=43, run_id="run-bad", head_sha="deadbeef"),
            headers=HEADERS,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/coordination/leases/claim",
            json=_claim_body(item_number=43, run_id="run-bool", expect_epoch=True),
            headers=HEADERS,
        ).status_code
        == 422
    )
    with pytest.raises(ContractError):
        service.work_lease_log("Runner_Dashboard", "pr", 42, limit=True)

    # Renewing PR lease with different head_sha is refused 409.
    mismatch = client.post(
        "/api/coordination/leases/claim",
        json=_claim_body(item_type="pr", item_number=42, run_id="run-pr-1", head_sha=SHA_B),
        headers=HEADERS,
    )
    assert mismatch.status_code == 409
    assert "head_mismatch" in mismatch.json()["detail"]

    # Three-actor interleaving preserves invariant, and raw-SQL forgery is caught.
    clock.t += 31
    for step, actor in enumerate(("cursor", "claude", "codex"), start=2):
        rec = service.claim(
            _claim_body(
                item_type="pr", item_number=42, holder=actor, lane_id=f"l-{step}", run_id=f"r-{step}", head_sha=SHA_A
            )
        )
        assert rec["epoch"] == step
        service.release(
            {
                "repo": "Runner_Dashboard",
                "item_type": "pr",
                "item_number": 42,
                "holder": actor,
                "lease_token": rec["lease_token"],
            }
        )
    assert service.verify_work_lease_lineage("Runner_Dashboard", "pr", 42) == []

    # Forged duplicate mint for predecessor epoch 1 must be caught by recomputed verifier.
    service._db.execute(
        "INSERT INTO work_lease_log (repo, item_type, item_number, event, outcome, epoch, prev_epoch, at) "
        "VALUES ('Runner_Dashboard', 'pr', 42, 'minted', 'accepted', 2, 1, 1700000100.0)"
    )
    violations = service.verify_work_lease_lineage("Runner_Dashboard", "pr", 42)
    assert violations


def test_pre_upgrade_work_leases_table_migrates_in_place(tmp_path: Path) -> None:
    """Existing pre-#5278 work_leases rows migrate cleanly without losing liveness or lineage."""
    db_path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE work_leases (repo TEXT NOT NULL, item_type TEXT NOT NULL, item_number INTEGER NOT NULL,"
        " holder TEXT NOT NULL, lane_id TEXT NOT NULL, run_id TEXT NOT NULL, ttl_sec INTEGER NOT NULL,"
        " expires_at REAL NOT NULL, claimed_at REAL NOT NULL, PRIMARY KEY (repo, item_type, item_number))"
    )
    conn.execute(
        "INSERT INTO work_leases VALUES "
        "('Runner_Dashboard', 'issue', 77, 'cursor', 'lane-a', 'run-old', 30, 1700000030.0, 1700000000.0)"
    )
    conn.commit()
    conn.close()

    clock = Clock(1_700_000_010.0)
    service = LaneExitService(db_path, config=_config(), clock=clock, sender=lambda *_a: 202)
    assert service.list_leases("Runner_Dashboard")[0]["epoch"] == 1
    with pytest.raises(LeaseConflictError):
        service.claim(_claim_body(item_number=77, lane_id="lane-b", run_id="run-new"))
    clock.t += 30
    reclaimed = service.claim(_claim_body(item_number=77, lane_id="lane-b", run_id="run-new", expect_epoch=1))
    assert reclaimed["epoch"] == 2
    assert service.verify_work_lease_lineage("Runner_Dashboard", "issue", 77) == []
