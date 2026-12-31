from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from identity import Principal, principal_has_scope, require_scope
from routers import staff_dispatcher
from staff.dispatcher_metrics import (
    DispatcherRateLimitError,
    dispatcher_origin,
    dispatcher_rows_since,
    record_dispatcher_fallback,
)
from staff.store import RunRecord, RunStore

from staff import idempotency

READER = Principal(id="reader", type="human", name="Reader", roles=[], scopes=["staff.read"])
WRITER = Principal(id="agent-grok", type="bot", name="Grok", roles=[], scopes=["staff.dispatcher.ledger.write"])


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    store = RunStore(tmp_path / "runs.sqlite3")
    monkeypatch.setattr("staff.runner.get_store", lambda: store)
    monkeypatch.setattr(staff_dispatcher, "get_runner", lambda: type("R", (), {"store": store})())
    monkeypatch.setattr(idempotency, "_GLOBAL_IDEMPOTENCY_STORE", idempotency.IdempotencyStore(tmp_path / "idem.db"))
    app = FastAPI()
    app.include_router(staff_dispatcher.router, prefix="/api/v1/staff")
    app.dependency_overrides[require_scope("staff.read")] = lambda: READER
    app.dependency_overrides[require_scope("staff.dispatcher.ledger.write")] = lambda: WRITER
    with TestClient(app) as test_client:
        test_client.store = store  # type: ignore[attr-defined]
        yield test_client


@pytest.mark.unit
def test_metrics_aggregate_dispatches_and_fallbacks_by_day(client: TestClient) -> None:
    store: RunStore = client.store  # type: ignore[attr-defined]
    today = datetime.now(UTC).date().isoformat()
    timestamp = f"{today}T12:00:00Z"
    store.create_run(
        RunRecord(
            id="grok-run",
            role="worker",
            provider="codex",
            model=None,
            machine="node",
            repo="repo",
            target_kind="issue",
            target_ref="1",
            prompt="",
            requested_by="principal:agent-grok",
            created_at=timestamp,
            status="succeeded",
            verification="verified",
        )
    )
    store.create_run(
        RunRecord(
            id="manual-run",
            role="worker",
            provider="codex",
            model=None,
            machine="node",
            repo="repo",
            target_kind="issue",
            target_ref="2",
            prompt="",
            requested_by="principal:human",
            created_at=timestamp,
            status="succeeded",
            verification="unverified",
        )
    )
    saved_grok_run = store.get_run("grok-run")
    assert saved_grok_run is not None
    assert saved_grok_run.dispatched_by == "principal:agent-grok"
    assert saved_grok_run.dispatch_origin == "grok"
    record_dispatcher_fallback(
        store.path,
        reason="hub_unreachable",
        task_class="small",
        est_grok_turns=3,
        created_at=timestamp,
        principal="principal:agent-grok",
        idempotency_key="fallback-1",
        rate_window_since=f"{today}T00:00:00Z",
    )

    response = client.get("/api/v1/staff/dispatcher/metrics", params={"days": 1})

    assert response.status_code == 200, response.text
    day = response.json()["days"][0]
    assert day["dispatch_ratio"] == pytest.approx(0.5)
    assert day["fallbacks_by_reason"] == {"hub_unreachable": 1}
    assert day["verified_success_rate"] == pytest.approx(0.5)
    assert day["false_success_count"] == 1
    assert day["estimated_grok_turns_avoided"] == {"value": 3, "estimate": True}
    assert day["reported_fallback_hours_by_role"] == {}
    assert day["unmeasured_fallbacks"] == 1


@pytest.mark.unit
def test_not_applicable_successes_are_not_false_successes(client: TestClient) -> None:
    """#3048: a run with nothing to verify is neither a false success nor in the rate denominator."""
    store: RunStore = client.store  # type: ignore[attr-defined]
    timestamp = f"{datetime.now(UTC).date().isoformat()}T12:00:00Z"
    verdicts = {"sweep": "not_applicable", "pr-run": "verified", "empty-run": "no_change", "pending-run": "unverified"}
    for run_id, verdict in verdicts.items():
        store.create_run(
            RunRecord(
                id=run_id,
                role="worker",
                provider="claude",
                model=None,
                machine="node",
                repo="repo",
                target_kind="issue",
                target_ref=run_id,
                prompt="",
                requested_by="principal:human",
                created_at=timestamp,
                status="succeeded",
                verification=verdict,
            )
        )

    day = client.get("/api/v1/staff/dispatcher/metrics", params={"days": 1}).json()["days"][0]

    assert day["false_success_count"] == 2
    assert day["verified_success_rate"] == pytest.approx(1 / 3)


@pytest.mark.unit
def test_ledger_is_idempotent_and_rejects_unknown_reason(client: TestClient) -> None:
    headers = {"Idempotency-Key": "fallback-1"}
    body = {"reason": "held", "task_class": "small", "est_grok_turns": 2}

    first = client.post("/api/v1/staff/dispatcher/ledger", json=body, headers=headers)
    replay = client.post("/api/v1/staff/dispatcher/ledger", json=body, headers=headers)
    invalid = client.post(
        "/api/v1/staff/dispatcher/ledger",
        json={**body, "reason": "unknown"},
        headers={"Idempotency-Key": "fallback-2"},
    )

    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json()
    assert first.json()["fallback"].keys() == {*body, "created_at"}
    assert invalid.status_code == 422


@pytest.mark.unit
def test_fallback_hours_use_only_reported_seconds_once_per_key_and_utc_day(client: TestClient) -> None:
    base = {"reason": "held", "task_class": "small", "est_grok_turns": 2}
    url = "/api/v1/staff/dispatcher/ledger"
    for index, (role, seconds) in enumerate([("pm", 1800), ("pm", 900), ("bob", 3600), ("other", 0)]):
        body = {**base, "role": role, "fallback_seconds": seconds}
        headers = {"Idempotency-Key": f"duration-{index}"}
        first = client.post(url, json=body, headers=headers)
        assert first.status_code == 200, first.text
        assert first.json()["fallback"]["fallback_seconds"] == seconds
        assert client.post(url, json=body, headers=headers).json() == first.json()
        assert client.post(url, json={**body, "fallback_seconds": seconds + 1}, headers=headers).status_code == 409
    assert client.post(url, json=base, headers={"Idempotency-Key": "legacy"}).status_code == 200
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    record_dispatcher_fallback(
        staff_dispatcher.get_runner().store.path,
        reason="held",
        task_class="small",
        est_grok_turns=1,
        principal="principal:other",
        idempotency_key="previous-day",
        created_at=f"{yesterday}T00:00:00.500000Z",
        rate_window_since=yesterday,
        role="bob",
        fallback_seconds=4500,
    )
    prior, today = client.get("/api/v1/staff/dispatcher/metrics?days=2").json()["days"]
    assert prior["reported_fallback_hours_by_role"] == {"bob": 1.25}
    assert prior["unmeasured_fallbacks"] == 0
    assert today["reported_fallback_hours_by_role"] == {"pm": 0.75, "bob": 1.0, "other": 0.0}
    assert today["unmeasured_fallbacks"] == 1
    assert today["fallbacks_by_reason"] == {"held": 5}
    assert today["estimated_grok_turns_avoided"] == {"value": 10, "estimate": True}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("role", "seconds"),
    [
        ("bob", None),
        (None, 1),
        (" Bob ", 1),
        (" ", 1),
        ("bob", -1),
        ("bob", True),
        ("bob", "1"),
        ("bob", 1.5),
        ("bob", 2**53),
    ],
)
def test_ledger_rejects_invalid_measurements(client: TestClient, role: str | None, seconds: object) -> None:
    response = client.post(
        "/api/v1/staff/dispatcher/ledger",
        json={"reason": "held", "task_class": "test", "est_grok_turns": 0, "role": role, "fallback_seconds": seconds},
        headers={"Idempotency-Key": "invalid-duration"},
    )
    assert response.status_code == 422
    assert client.get("/api/v1/staff/dispatcher/metrics?days=1").json()["days"][0]["grok_fallbacks"] == 0


@pytest.mark.unit
def test_old_ledger_migrates_twice_without_inventing_a_duration(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE dispatcher_fallbacks (
                id INTEGER PRIMARY KEY, idempotency_key TEXT, principal TEXT, reason TEXT,
                task_class TEXT, est_grok_turns INTEGER, created_at TEXT, UNIQUE(principal, idempotency_key)
            );
            INSERT INTO dispatcher_fallbacks VALUES (1, 'key', 'test', 'held', 'task', 2, '2026-01-01T00:00:00Z');
        """)
    for _ in range(2):
        RunStore(path).close()
        _, rows = dispatcher_rows_since(path, "2026-01-01")
        assert len(rows) == 1
        assert rows[0]["role"] is rows[0]["fallback_seconds"] is None
        assert rows[0]["est_grok_turns"] == 2


@pytest.mark.unit
def test_write_only_ledger_scope_cannot_read_metrics(client: TestClient) -> None:
    assert principal_has_scope(WRITER, "staff.dispatcher.ledger.write")
    assert not principal_has_scope(WRITER, "staff.read")


@pytest.mark.unit
def test_run_origin_uses_authenticated_principal_type_and_identity() -> None:
    assert dispatcher_origin("principal:agent-grok", "bot") == "grok"
    assert dispatcher_origin("principal:agent-codex-hands", "bot") == "grok"
    assert dispatcher_origin("principal:grok-barb", "bot") == "grok"
    assert dispatcher_origin("principal:operator", "human") == "console"
    assert dispatcher_origin("principal:unknown-agent", "bot") == "other"


@pytest.mark.unit
def test_empty_metrics_days_are_zero_filled(client: TestClient) -> None:
    response = client.get("/api/v1/staff/dispatcher/metrics", params={"days": 2})

    assert response.status_code == 200, response.text
    assert [day["dispatch_ratio"] for day in response.json()["days"]] == [0.0, 0.0]
    assert [day["estimated_grok_turns_avoided"] for day in response.json()["days"]] == [
        {"value": 0, "estimate": True},
        {"value": 0, "estimate": True},
    ]


@pytest.mark.unit
def test_dispatcher_ledger_enforces_per_principal_rate_cap(client: TestClient) -> None:
    store: RunStore = client.store  # type: ignore[attr-defined]
    today = datetime.now(UTC).date().isoformat()
    for index in range(60):
        record_dispatcher_fallback(
            store.path,
            reason="held",
            task_class="small",
            est_grok_turns=1,
            created_at=f"{today}T12:00:00Z",
            principal="principal:agent-grok",
            idempotency_key=f"rate-{index}",
            rate_window_since=f"{today}T00:00:00Z",
        )

    with pytest.raises(DispatcherRateLimitError):
        record_dispatcher_fallback(
            store.path,
            reason="held",
            task_class="small",
            est_grok_turns=1,
            created_at=f"{today}T12:01:00Z",
            principal="principal:agent-grok",
            idempotency_key="rate-61",
            rate_window_since=f"{today}T00:00:00Z",
        )
