"""Hub ingest for shepherd ISA-18.2 sweeps (#4857 exact-head review).

The merge shepherd runs on the bulk pool, so every alarm side effect (agent-bus
wake, operator push, BudgetGuard, latch state) must evaluate on the hub, where
those live seams exist. The job posts compact sweep facts to this route.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = str(_REPO_ROOT / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from identity import Principal, require_scope  # noqa: E402
from staff.isa18_abnormal_alarms import OperatorAlarm, SweepResult, WakeEnvelope  # noqa: E402


class _FakeController:
    def __init__(self) -> None:
        self.heartbeats: list[datetime] = []
        self.sweeps: list[tuple[Any, ...]] = []

    def observe_heartbeat(self, *, now: datetime) -> None:
        self.heartbeats.append(now)

    def observe_facts(
        self,
        repo: str,
        queue_depth: int,
        pulls: tuple[Any, ...],
        *,
        now: datetime,
        quota_fraction: float | None = None,
    ) -> SweepResult:
        self.sweeps.append((repo, queue_depth, tuple(pulls), now, quota_fraction))
        return SweepResult(
            (WakeEnvelope("isa18-queue_starvation-UD-9", "UpstreamDrift", "tier1", "queue_starvation", 11, "wake"),),
            (OperatorAlarm("isa18-quota-UD-10", "UpstreamDrift", "tier2", "quota_pressure", "quota 0.9"),),
            (("manual_hold", "coalesced"),),
        )


@pytest.fixture()
def harness(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, _FakeController]:
    import routers.staff_isa18 as staff_isa18

    ctrl = _FakeController()
    monkeypatch.setattr(staff_isa18, "default_controller", lambda: ctrl)
    app = FastAPI()
    app.include_router(staff_isa18.router, prefix="/api/v1/staff")
    peer = Principal(id="fleet-peer", type="bot", name="Fleet Peer", roles=["fleet-peer"])
    app.dependency_overrides[require_scope("staff.relay.write")] = lambda: peer
    return TestClient(app, headers={"X-Requested-With": "XMLHttpRequest"}), ctrl


@pytest.mark.unit
def test_heartbeat_event_reaches_the_hub_controller(harness: tuple[TestClient, _FakeController]) -> None:
    client, ctrl = harness
    resp = client.post(
        "/api/v1/staff/isa18/sweep",
        json={"event": "heartbeat", "observed_at": "2026-12-02T13:00:00+00:00"},
    )
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert ctrl.heartbeats == [datetime(2026, 12, 2, 13, 0, tzinfo=UTC)]


@pytest.mark.unit
def test_repo_sweep_maps_pull_facts_and_echoes_the_verdict(harness: tuple[TestClient, _FakeController]) -> None:
    client, ctrl = harness
    resp = client.post(
        "/api/v1/staff/isa18/sweep",
        json={
            "event": "repo_sweep",
            "observed_at": "2026-12-02T13:20:00+00:00",
            "repo": "D-sorganization/UpstreamDrift",
            "queue_depth": 0,
            "pulls": [
                {"number": 11, "eligible_unheld": True},
                {"number": 12, "manual_hold": True},
            ],
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["wakes"] == ["isa18-queue_starvation-UD-9"]
    assert payload["operator"] == ["quota_pressure"]
    assert payload["skips"] == [["manual_hold", "coalesced"]]
    repo, queue_depth, pulls, now, quota = ctrl.sweeps[0]
    assert repo == "D-sorganization/UpstreamDrift" and queue_depth == 0
    assert quota is None and now.tzinfo is not None
    assert [p.number for p in pulls] == [11, 12]
    assert pulls[0].eligible_unheld and pulls[1].manual_hold


@pytest.mark.unit
def test_naive_timestamp_and_unknown_fields_are_rejected(harness: tuple[TestClient, _FakeController]) -> None:
    client, ctrl = harness
    naive = client.post(
        "/api/v1/staff/isa18/sweep",
        json={"event": "heartbeat", "observed_at": "2026-12-02T13:00:00"},
    )
    assert naive.status_code == 422
    extra = client.post(
        "/api/v1/staff/isa18/sweep",
        json={"event": "heartbeat", "observed_at": "2026-12-02T13:00:00+00:00", "admin": True},
    )
    assert extra.status_code == 422
    assert ctrl.heartbeats == []
