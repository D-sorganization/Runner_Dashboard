"""API tests for the TTL path/issue lease endpoints (#3931 S1).

Clean-room: built from public docs/behavior descriptions only.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("DASHBOARD_PATH_LEASE_DB_PATH", str(tmp_path / "path_leases.sqlite3"))
    from fastapi.testclient import TestClient
    from identity import require_fleet_peer, require_scope
    from server import app

    write_dep = require_scope("coordination.write")
    app.dependency_overrides[require_fleet_peer] = lambda: "test-peer"
    app.dependency_overrides[write_dep] = lambda: "test-writer"
    try:
        yield TestClient(app, raise_server_exceptions=False, headers={"X-Requested-With": "XMLHttpRequest"})
    finally:
        app.dependency_overrides.pop(require_fleet_peer, None)
        app.dependency_overrides.pop(write_dep, None)


def _acquire(client: Any, scope: str = "issue:1", owner: str = "claude-a", ttl: float = 3600) -> dict[str, Any]:
    resp = client.post(
        "/api/v1/path-leases/acquire",
        json={"repo": "Runner_Dashboard", "scope": scope, "owner": owner, "ttl_seconds": ttl},
    )
    assert resp.status_code == 200
    return resp.json()


def test_check_on_empty_store_is_not_held(client: Any) -> None:
    resp = client.get("/api/v1/path-leases/check", params={"repo": "Runner_Dashboard", "scope": "issue:1"})
    assert resp.status_code == 200
    assert resp.json() == {"held": False, "lease": None}


def test_acquire_then_check_reports_held(client: Any) -> None:
    lease = _acquire(client)
    check = client.get("/api/v1/path-leases/check", params={"repo": "Runner_Dashboard", "scope": "issue:1"})
    assert check.json() == {"held": True, "lease": lease}


def test_acquire_conflict_returns_409(client: Any) -> None:
    _acquire(client, owner="claude-a")
    conflict = client.post(
        "/api/v1/path-leases/acquire",
        json={"repo": "Runner_Dashboard", "scope": "issue:1", "owner": "codex-g", "ttl_seconds": 3600},
    )
    assert conflict.status_code == 409


def test_renew_extends_ttl_but_rejects_non_owner(client: Any) -> None:
    lease = _acquire(client, ttl=60)
    renewed = client.post(
        "/api/v1/path-leases/renew", json={"lease_id": lease["lease_id"], "owner": "claude-a", "ttl_seconds": 3600}
    )
    assert renewed.status_code == 200
    assert renewed.json()["expires_at"] > lease["expires_at"]

    rejected = client.post(
        "/api/v1/path-leases/renew", json={"lease_id": lease["lease_id"], "owner": "codex-g", "ttl_seconds": 3600}
    )
    assert rejected.status_code == 409


def test_release_frees_the_scope_but_rejects_non_owner(client: Any) -> None:
    lease = _acquire(client)
    rejected = client.post("/api/v1/path-leases/release", json={"lease_id": lease["lease_id"], "owner": "codex-g"})
    assert rejected.status_code == 409

    released = client.post("/api/v1/path-leases/release", json={"lease_id": lease["lease_id"], "owner": "claude-a"})
    assert released.status_code == 204
    check = client.get("/api/v1/path-leases/check", params={"repo": "Runner_Dashboard", "scope": "issue:1"})
    assert check.json() == {"held": False, "lease": None}


def test_renew_unknown_lease_is_409(client: Any) -> None:
    resp = client.post(
        "/api/v1/path-leases/renew", json={"lease_id": "not-a-real-id", "owner": "claude-a", "ttl_seconds": 3600}
    )
    assert resp.status_code == 409


# -- #5278 shared-table contract over HTTP (epoch/run CAS + claim log) ----


def _acquire_raw(client: Any, **extra: Any) -> Any:
    body: dict[str, Any] = {"repo": "Runner_Dashboard", "scope": "pr:5278", "owner": "host-a", "ttl_seconds": 600}
    body.update(extra)
    return client.post("/api/v1/path-leases/acquire", json=body)


def _claim_log(client: Any, limit: int = 200) -> Any:
    return client.get(
        "/api/v1/path-leases/claim-log", params={"repo": "Runner_Dashboard", "scope": "pr:5278", "limit": limit}
    )


def test_acquire_over_http_surfaces_epoch_and_run_id(client: Any) -> None:
    resp = _acquire_raw(client, run_id="lane-a", expect_epoch=0)
    assert resp.status_code == 200
    lease = resp.json()
    assert lease["epoch"] == 1 and lease["run_id"] == "lane-a"

    check = client.get("/api/v1/path-leases/check", params={"repo": "Runner_Dashboard", "scope": "pr:5278"})
    assert check.json() == {"held": True, "lease": lease}


def test_two_hosts_racing_over_http_produce_exactly_one_claim(client: Any) -> None:
    assert _acquire_raw(client, run_id="lane-a").status_code == 200
    conflict = _acquire_raw(client, owner="host-b", run_id="lane-b")
    assert conflict.status_code == 409 and "host-a" in conflict.json()["detail"]

    same_holder_other_lane = _acquire_raw(client, run_id="lane-b")
    assert same_holder_other_lane.status_code == 409 and "held" in same_holder_other_lane.json()["detail"]


def test_stale_read_over_http_cannot_double_claim_and_is_logged(client: Any) -> None:
    lease = _acquire_raw(client, run_id="lane-a").json()
    stale = _acquire_raw(client, owner="host-b", run_id="lane-b", expect_epoch=lease["epoch"] - 1)
    assert stale.status_code == 409 and "stale_read" in stale.json()["detail"]

    live = client.get("/api/v1/path-leases/check", params={"repo": "Runner_Dashboard", "scope": "pr:5278"}).json()
    assert live["lease"]["owner"] == "host-a"

    log = _claim_log(client)
    assert log.status_code == 200
    entries = log.json()["entries"]
    assert [(e["event"], e["outcome"]) for e in entries] == [("minted", "accepted"), ("stale_read", "rejected")]


def test_expired_lease_reclaim_over_http_mints_next_epoch(client: Any) -> None:
    import time

    first = _acquire_raw(client, ttl_seconds=0.05).json()
    assert first["epoch"] == 1
    time.sleep(0.1)

    reclaimed = _acquire_raw(client, owner="host-b", expect_epoch=1)
    assert reclaimed.status_code == 200
    assert reclaimed.json()["epoch"] == 2 and reclaimed.json()["lease_id"] != first["lease_id"]

    entries = _claim_log(client).json()["entries"]
    accepted = [(e["event"], e["epoch"]) for e in entries if e["outcome"] == "accepted"]
    assert accepted == [("minted", 1), ("reclaimed", 2)]
    assert entries[-1]["abandoned_lease_id"] == first["lease_id"]


def test_invalid_cas_inputs_over_http_are_422_and_write_nothing(client: Any) -> None:
    for extra in (
        {"expect_epoch": True},
        {"expect_epoch": 1.5},
        {"expect_epoch": -1},
        {"expect_epoch": 2**63},
        {"expect_epoch": "2"},
        {"run_id": ""},
        {"run_id": "   "},
        {"run_id": 7},
    ):
        assert _acquire_raw(client, **extra).status_code == 422, extra
    check = client.get("/api/v1/path-leases/check", params={"repo": "Runner_Dashboard", "scope": "pr:5278"})
    assert check.json() == {"held": False, "lease": None}  # nothing was written
    assert _claim_log(client).json()["entries"] == []


def test_blank_identity_and_bad_ttl_over_http_are_422_and_write_nothing(client: Any) -> None:
    for extra in (
        {"repo": "   "},
        {"scope": "   "},
        {"owner": ""},
        {"owner": "   "},
        {"ttl_seconds": True},
        {"ttl_seconds": "600"},
        {"ttl_seconds": 10**400},
        {"ttl_seconds": 1e-12},
    ):
        assert _acquire_raw(client, **extra).status_code == 422, extra
    check = client.get("/api/v1/path-leases/check", params={"repo": "Runner_Dashboard", "scope": "pr:5278"})
    assert check.json() == {"held": False, "lease": None}
    assert _claim_log(client).json()["entries"] == []


def test_blank_identity_on_reads_over_http_is_422_not_500(client: Any) -> None:
    # Reads share the same claim key as writes, so the store's identity
    # contract must surface as a typed 422 instead of an unhandled
    # ValueError escaping the route as a 500.
    for params in (
        {"repo": "   ", "scope": "pr:5278"},
        {"repo": "Runner_Dashboard", "scope": "   "},
    ):
        check = client.get("/api/v1/path-leases/check", params=params)
        assert check.status_code == 422, (params, check.text)
        log = client.get("/api/v1/path-leases/claim-log", params=params)
        assert log.status_code == 422, (params, log.text)


def test_claim_log_limit_is_bounded(client: Any) -> None:
    _acquire_raw(client)
    assert _claim_log(client, limit=0).status_code == 422
    assert _claim_log(client, limit=1001).status_code == 422
    limited = _claim_log(client, limit=1)
    assert limited.status_code == 200 and len(limited.json()["entries"]) == 1


def test_renew_rejects_a_ttl_that_rounds_away_without_losing_the_lease(client: Any) -> None:
    lease = _acquire_raw(client).json()
    history = _claim_log(client).json()
    response = client.post(
        "/api/v1/path-leases/renew",
        json={"lease_id": lease["lease_id"], "owner": lease["owner"], "ttl_seconds": 1e-12},
    )
    assert response.status_code == 422
    check = client.get("/api/v1/path-leases/check", params={"repo": lease["repo"], "scope": lease["scope"]})
    assert check.json() == {"held": True, "lease": lease}
    assert _claim_log(client).json() == history


@pytest.mark.parametrize(
    ("operation", "status"),
    [
        ("acquire", 200),
        ("check", 200),
        ("claim-log", 200),
        ("renew", 200),
        ("release", 204),
        ("conflict", 409),
        ("invalid", 422),
    ],
)
def test_request_closes_path_lease_store(
    client: Any, monkeypatch: pytest.MonkeyPatch, operation: str, status: int
) -> None:
    """Retain the real store so garbage collection cannot mask missing cleanup."""
    from path_lease_store import PathLeaseStore
    from routers import path_leases

    key = {"repo": "Runner_Dashboard", "scope": "pr:5278"}
    lease = _acquire_raw(client).json()
    opened: list[PathLeaseStore] = []

    def track_store(path: Path) -> PathLeaseStore:
        store = PathLeaseStore(path)
        opened.append(store)
        return store

    monkeypatch.setattr(path_leases, "PathLeaseStore", track_store)
    try:
        if operation == "acquire":
            response = _acquire_raw(client, scope="pr:2")
        elif operation == "conflict":
            response = _acquire_raw(client, owner="host-b")
        elif operation == "invalid":
            response = client.get("/api/v1/path-leases/check", params={**key, "scope": " "})
        elif operation in {"check", "claim-log"}:
            response = client.get(f"/api/v1/path-leases/{operation}", params=key)
        else:
            body = {"lease_id": lease["lease_id"], "owner": lease["owner"]}
            if operation == "renew":
                body["ttl_seconds"] = 3600
            response = client.post(f"/api/v1/path-leases/{operation}", json=body)
        assert response.status_code == status
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            opened[0].read_all()
    finally:
        for store in opened:
            store.close()


@pytest.mark.parametrize("state", ["live", "expired", "released"])
def test_malformed_path_epoch_is_a_conflict_not_a_response_error(client: Any, tmp_path: Path, state: str) -> None:
    lease = _acquire(client)
    with closing(sqlite3.connect(tmp_path / "path_leases.sqlite3")) as db, db:
        # Simulate an old database without the epoch constraint.
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute(
            "UPDATE path_leases SET epoch=1.5, state=?, expires_at=?",
            ("released" if state == "released" else "held", 0 if state == "expired" else lease["expires_at"]),
        )
    key = {"repo": lease["repo"], "scope": lease["scope"]}
    assert client.get("/api/v1/path-leases/check", params=key).status_code == 409
    assert (
        client.post(
            "/api/v1/path-leases/renew",
            json={"lease_id": lease["lease_id"], "owner": lease["owner"], "ttl_seconds": 600},
        ).status_code
        == 409
    )


@pytest.mark.parametrize(
    ("state", "expiry"),
    [("unknown", 0), ("held", float("-inf")), ("held", "2020-01-01"), ("held", "broken")],
)
def test_invalid_path_lease_blocks_only_the_affected_scope(
    client: Any, tmp_path: Path, state: str, expiry: object
) -> None:
    lease = _acquire_raw(client).json()
    history = _claim_log(client).json()
    with closing(sqlite3.connect(tmp_path / "path_leases.sqlite3")) as db, db:
        db.execute("UPDATE path_leases SET state=?, expires_at=?", (state, expiry))
    key = {"repo": lease["repo"].lower(), "scope": lease["scope"]}
    assert client.get("/api/v1/path-leases/check", params=key).status_code == 409
    assert _acquire_raw(client, **key, owner="other", expect_epoch=lease["epoch"]).status_code == 409
    token = {"lease_id": lease["lease_id"], "owner": lease["owner"]}
    assert client.post("/api/v1/path-leases/renew", json={**token, "ttl_seconds": 60}).status_code == 409
    assert client.post("/api/v1/path-leases/release", json=token).status_code == 409
    assert _claim_log(client).json() == history
    other = _acquire(client, scope="issue:5278")
    assert client.get("/api/v1/path-leases/check", params={**key, "scope": other["scope"]}).json()["lease"] == other


@pytest.mark.parametrize("released", [False, True])
@pytest.mark.parametrize("operation", ["check", "acquire", "cas", "stale"])
def test_missing_path_row_cannot_restart_an_epoch(client: Any, tmp_path: Path, released: bool, operation: str) -> None:
    lease = _acquire_raw(client).json()
    if released:
        token = {"lease_id": lease["lease_id"], "owner": lease["owner"]}
        assert client.post("/api/v1/path-leases/release", json=token).status_code == 204
    history = _claim_log(client).json()
    path = tmp_path / "path_leases.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM path_leases")

    key = {"repo": lease["repo"].lower(), "scope": lease["scope"]}
    if operation == "check":
        response = client.get("/api/v1/path-leases/check", params=key)
    else:
        expected = {"acquire": None, "cas": 0, "stale": 1}[operation]
        response = _acquire_raw(client, **key, owner="host-b", expect_epoch=expected)
    assert response.status_code == 409
    assert "missing path lease" in response.json()["detail"]
    assert _claim_log(client).json() == history
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM path_leases").fetchall() == []
    assert _acquire_raw(client, scope=lease["scope"].upper()).status_code == 200
    assert _acquire_raw(client, repo="Other").status_code == 200


def test_rejected_path_history_allows_the_first_mint(client: Any) -> None:
    assert _acquire_raw(client, expect_epoch=1).status_code == 409
    key = {"repo": "runner_dashboard", "scope": "pr:5278"}
    assert client.get("/api/v1/path-leases/check", params=key).json() == {"held": False, "lease": None}
    assert _acquire_raw(client, **key, expect_epoch=0).json()["epoch"] == 1


@pytest.mark.parametrize("operation", ["check", "reclaim", "reacquire", "renew", "release"])
def test_restored_path_row_cannot_override_a_newer_decision(client: Any, tmp_path: Path, operation: str) -> None:
    lease = _acquire_raw(client).json()
    token = {"lease_id": lease["lease_id"], "owner": lease["owner"]}
    key = {"repo": lease["repo"].lower(), "scope": lease["scope"]}
    prefix = "/api/v1/path-leases"
    if operation == "reclaim":
        assert client.post(f"{prefix}/release", json=token).status_code == 204
    with closing(sqlite3.connect(tmp_path / "path_leases.sqlite3", isolation_level=None)) as db:
        before = db.execute("SELECT * FROM path_leases").fetchall()
        db.execute("CREATE TEMP TABLE snapshot AS SELECT * FROM path_leases")
        if operation == "reclaim":
            assert _acquire_raw(client, owner="host-b").json()["epoch"] == 2
        else:
            assert client.post(f"{prefix}/release", json=token).status_code == 204
        assert _acquire_raw(client, expect_epoch=99).status_code == 409
        history = _claim_log(client).json()
        db.execute("INSERT OR REPLACE INTO path_leases SELECT * FROM snapshot")

        if operation == "check":
            response = client.get(f"{prefix}/check", params=key)
        elif operation in ("reclaim", "reacquire"):
            response = _acquire_raw(client, **key, expect_epoch=1)
        elif operation == "renew":
            response = client.post(f"{prefix}/renew", json={**token, "ttl_seconds": 60})
        else:
            response = client.post(f"{prefix}/release", json=token)
        assert response.status_code == 409, response.text
        assert "history" in response.json()["detail"]
        assert lease["lease_id"] not in response.text
        assert db.execute("SELECT * FROM path_leases").fetchall() == before
        assert _claim_log(client).json() == history
        assert _acquire_raw(client, scope=lease["scope"].upper()).status_code == 200
