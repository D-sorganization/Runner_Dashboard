"""Contract tests for lane-exit coalescing, work leases, and OpenBot refill (#4917).

Exercises the production router and ``lane_exit`` service. Webhook delivery is
injected so the suite never touches the network.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import TypedDict

import lane_exit
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from lane_exit import LaneExitConfig, LaneExitService, get_service

TOKEN = "test-bearer-token"  # pragma: allowlist secret
SECRET = "test-webhook-secret"  # pragma: allowlist secret
REPO = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


def _config(**overrides: object) -> LaneExitConfig:
    raw: dict[str, object] = {
        "bearer_token": TOKEN,
        "webhook_url": "http://127.0.0.1:9/openbot",
        "webhook_secret": SECRET,
        "enabled": True,
        "shadow_mode": False,
        "debounce_s": 0.0,
        "wake_budget_per_hour": 18,
        "starvation_ttl_s": 300.0,
    }
    raw.update(overrides)
    return LaneExitConfig(**raw)  # type: ignore[arg-type]


_Deliveries = list[tuple[str, dict[str, str], bytes]]


def _world(tmp_path: Path, **cfg: object) -> tuple[TestClient, LaneExitService, Clock, _Deliveries]:
    sent: _Deliveries = []

    def sender(url: str, headers: dict[str, str], body: bytes) -> int:
        sent.append((url, headers, body))
        return 202

    clock = Clock()
    service = LaneExitService(tmp_path / "lane_exit.sqlite3", config=_config(**cfg), clock=clock, sender=sender)
    app = FastAPI()
    app.dependency_overrides[get_service] = lambda: service
    app.include_router(lane_exit.router)
    return TestClient(app), service, clock, sent


def _exit(run_id: str = "run-1", **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "host": "desk",
        "lane_id": "lane-a",
        "provider": "grok",
        "run_id": run_id,
        "exit_code": 0,
        "elapsed_s": 120,
    }
    body.update(overrides)
    return body


def _post(client: TestClient, body: dict[str, object], token: str = TOKEN) -> Response:
    return client.post("/api/coordination/lane-exit", json=body, headers={"Authorization": f"Bearer {token}"})


def test_server_registers_lane_exit_router() -> None:
    source = (REPO / "backend" / "server.py").read_text(encoding="utf-8")
    assert "include_router(_lane_exit_router.router)" in source


def test_claim_sql_uses_on_conflict() -> None:
    source = (REPO / "backend" / "lane_exit.py").read_text(encoding="utf-8")
    assert "ON CONFLICT" in source
    assert "INSERT" in source


def test_launcher_finally_notifies_with_three_second_timeout() -> None:
    helper = (REPO / "scripts" / "lanes" / "lane-exit-notify.ps1").read_text(encoding="utf-8")
    launch = (REPO / "scripts" / "lanes" / "lane-launch.ps1").read_text(encoding="utf-8")
    assert "TimeoutSec 3" in helper
    assert "Send-LaneExitNotify" in helper
    assert "launch-grok-lane.ps1" in helper
    assert "launch-claude-sub-lane.ps1" in helper
    assert "Send-LaneExitNotify" in launch
    assert "finally" in launch


def test_auth_and_payload_preconditions(tmp_path: Path) -> None:
    client, _service, _clock, sent = _world(tmp_path)
    assert client.post("/api/coordination/lane-exit", json=_exit()).status_code == 401
    assert _post(client, _exit(), token="nope").status_code == 401
    assert _post(client, _exit(elapsed_s=-1)).status_code == 422
    assert _post(client, _exit(host="")).status_code == 422
    rejected = _exit()
    rejected["prompt"] = "do not store"
    assert _post(client, rejected).status_code == 422
    assert sent == []


def test_unconfigured_bearer_fails_closed(tmp_path: Path) -> None:
    client, _service, _clock, _sent = _world(tmp_path, bearer_token="")
    assert _post(client, _exit(), token="anything").status_code == 503


def test_idempotent_run_id(tmp_path: Path) -> None:
    client, _service, _clock, sent = _world(tmp_path)
    first = _post(client, _exit("same"))
    second = _post(client, _exit("same", elapsed_s=10, exit_code=1))
    assert first.status_code == 200
    assert first.json()["duplicate"] is False
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert len(sent) == 1
    assert (
        client.get("/api/coordination/lane-exit/metrics", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
            "deduped_exits"
        ]
        == 1
    )


def test_debounce_coalesces_to_one_signed_webhook(tmp_path: Path) -> None:
    client, _service, clock, sent = _world(tmp_path, debounce_s=20.0)
    assert _post(client, _exit("a", lane_id="lane-a")).json()["decision"] == "pending"
    assert _post(client, _exit("b", lane_id="lane-b", provider="claude")).json()["decision"] == "pending"
    assert sent == []
    clock.t += 19
    assert (
        client.post("/api/coordination/lane-exit/sweep", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
            "wakes_sent"
        ]
        == 0
    )
    clock.t += 1
    swept = client.post("/api/coordination/lane-exit/sweep", headers={"Authorization": f"Bearer {TOKEN}"})
    assert swept.status_code == 200
    assert swept.json()["wakes_sent"] == 1
    assert len(sent) == 1
    url, headers, body = sent[0]
    assert url.endswith("/openbot")
    assert headers["Content-Type"] == "application/json"
    delivery = headers["x-openbot-delivery-id"]
    timestamp = headers["x-openbot-timestamp"]
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", delivery)
    assert abs(int(timestamp) - int(clock.t)) <= 300
    mac = hmac.new(SECRET.encode(), f"{timestamp}.{delivery}.".encode() + body, hashlib.sha256).hexdigest()
    assert headers["x-openbot-signature"] == f"sha256={mac}"
    payload = json.loads(body)
    assert payload["type"] == "lane_exit_refill"
    assert payload["occurredAt"].endswith("Z")
    assert payload["data"]["coalesced_count"] == 2
    assert "prompt" not in json.dumps(payload)
    metrics = client.get("/api/coordination/lane-exit/metrics", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert metrics["eligible_exits"] == 2
    assert metrics["wakes_sent"] == 1
    assert metrics["dispatch_idle"]["count"] == 1
    assert metrics["dispatch_idle"]["median_s"] == pytest.approx(20.0)


def test_single_flight_schedules_trailing_recheck(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()
    sent: list[bytes] = []

    def sender(url: str, headers: dict[str, str], body: bytes) -> int:
        sent.append(body)
        if len(sent) == 1:
            entered.set()
            assert release.wait(2)
        return 202

    clock = Clock()
    service = LaneExitService(
        tmp_path / "lane_exit.sqlite3",
        config=_config(debounce_s=0.0),
        clock=clock,
        sender=sender,
    )
    worker = threading.Thread(target=lambda: service.record_exit(_exit("first")))
    worker.start()
    assert entered.wait(2)
    second = service.record_exit(_exit("second", lane_id="lane-b"))
    assert second["decision"] == "pending"
    assert len(sent) == 1
    release.set()
    worker.join(2)
    assert not worker.is_alive()
    assert len(sent) == 2
    assert json.loads(sent[1])["data"]["run_id"] == "second"


def test_fast_exit_cooldown_and_quarantine(tmp_path: Path) -> None:
    client, _service, clock, sent = _world(tmp_path)
    assert _post(client, _exit("fast-1", elapsed_s=10)).json()["decision"] == "fast_exit"
    assert _post(client, _exit("healthy-early")).json()["decision"] == "cooldown"
    clock.t += 119
    assert _post(client, _exit("healthy-119")).json()["decision"] == "cooldown"
    clock.t += 1
    assert _post(client, _exit("healthy-120")).json()["decision"] == "woke"
    assert len(sent) == 1

    # A second consecutive fast exit (no healthy run between them) extends the lane cooldown to 4 minutes.
    clock.t += 10
    assert _post(client, _exit("fast-2", elapsed_s=1)).json()["decision"] == "fast_exit"
    clock.t += 120
    assert _post(client, _exit("fast-3", elapsed_s=1)).json()["decision"] == "fast_exit"
    clock.t += 239
    assert _post(client, _exit("cooldown-4m")).json()["decision"] == "cooldown"
    clock.t += 1
    assert _post(client, _exit("pool-still-paused", lane_id="lane-other")).json()["decision"] == "provider_pause"

    headers = {"Authorization": f"Bearer {TOKEN}"}
    burst = {"provider": "claude", "lane_id": "lane-q", "elapsed_s": 1}
    assert _post(client, _exit("q1", **burst)).json()["decision"] == "fast_exit"
    assert _post(client, _exit("q2", **burst)).json()["decision"] == "fast_exit"
    assert _post(client, _exit("q3", **burst)).json()["decision"] == "fast_exit"
    metrics = client.get("/api/coordination/lane-exit/metrics", headers=headers).json()
    assert metrics["quarantined_lanes"] == 1
    assert metrics["breaker_trips"] >= 1
    assert _post(client, _exit("q-blocked", provider="claude", lane_id="lane-q")).json()["decision"] == "quarantine"
    cleared = client.post("/api/coordination/lane-exit/sweep", headers=headers)
    assert cleared.json()["quarantines_cleared"] == 1
    clock.t += 300  # provider-pool pause from the burst expires; sweep already cleared the lane latch
    assert _post(client, _exit("q-after-sweep", provider="claude", lane_id="lane-q")).json()["decision"] == "woke"


def test_healthy_run_clears_quarantine(tmp_path: Path) -> None:
    client, _service, clock, sent = _world(tmp_path)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    burst = {"provider": "codex", "lane_id": "lane-h", "elapsed_s": 1}
    for index in range(3):
        assert _post(client, _exit(f"h{index}", **burst)).json()["decision"] == "fast_exit"
    clock.t += 480
    assert _post(client, _exit("h-ok", provider="codex", lane_id="lane-h")).json()["decision"] == "woke"
    metrics = client.get("/api/coordination/lane-exit/metrics", headers=headers).json()
    assert metrics["quarantined_lanes"] == 0
    assert len(sent) == 1


def test_provider_pool_pause(tmp_path: Path) -> None:
    client, _service, clock, sent = _world(tmp_path)
    assert _post(client, _exit("p1", lane_id="lane-a", elapsed_s=5)).json()["decision"] == "fast_exit"
    clock.t += 30
    assert _post(client, _exit("p2", lane_id="lane-b", elapsed_s=5)).json()["decision"] == "fast_exit"
    paused = _post(client, _exit("p3", lane_id="lane-c", provider="grok"))
    assert paused.json()["decision"] == "provider_pause"
    other = _post(client, _exit("p4", lane_id="lane-d", provider="claude"))
    assert other.json()["decision"] == "woke"
    clock.t += 300
    assert _post(client, _exit("p5", lane_id="lane-c", provider="grok")).json()["decision"] == "woke"
    metrics = client.get("/api/coordination/lane-exit/metrics", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert metrics["provider_pauses"] >= 1
    assert len(sent) == 2


def test_starvation_suppresses_until_ttl_or_clear(tmp_path: Path) -> None:
    client, _service, clock, sent = _world(tmp_path)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    armed = client.post("/api/coordination/lane-exit/starved", json={"ttl_sec": 300}, headers=headers)
    assert armed.status_code == 200
    assert _post(client, _exit("hungry")).json()["decision"] == "starved"
    clock.t += 30
    assert _post(client, _exit("still-hungry")).json()["decision"] == "starved"
    metrics = client.get("/api/coordination/lane-exit/metrics", headers=headers).json()
    assert metrics["starved_idle"]["count"] >= 1
    assert metrics["starved_idle"]["median_s"] == pytest.approx(30.0)
    cleared = client.post("/api/coordination/lane-exit/starved", json={"clear": True}, headers=headers)
    assert cleared.status_code == 200
    assert _post(client, _exit("fed")).json()["decision"] == "woke"
    assert len(sent) == 1


def test_sweep_clears_starvation(tmp_path: Path) -> None:
    client, _service, _clock, _sent = _world(tmp_path)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    client.post("/api/coordination/lane-exit/starved", json={}, headers=headers)
    assert _post(client, _exit("s1")).json()["decision"] == "starved"
    client.post("/api/coordination/lane-exit/sweep", headers=headers)
    assert _post(client, _exit("s2")).json()["decision"] == "woke"


def test_wake_budget_degrades_to_sweep_only(tmp_path: Path) -> None:
    client, _service, clock, sent = _world(tmp_path, wake_budget_per_hour=1)
    assert _post(client, _exit("b1")).json()["decision"] == "woke"
    dropped = _post(client, _exit("b2", lane_id="lane-b"))
    assert dropped.json()["decision"] == "budget"
    assert len(sent) == 1
    metrics = client.get("/api/coordination/lane-exit/metrics", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert metrics["wake_budget_drops"] == 1
    clock.t += 3600
    assert _post(client, _exit("b3", lane_id="lane-c")).json()["decision"] == "woke"


def test_shadow_mode_logs_would_wake_without_posting(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    client, _service, _clock, sent = _world(tmp_path, shadow_mode=True)
    with caplog.at_level(logging.INFO, logger="dashboard.lane_exit"):
        body = _post(client, _exit("shadow")).json()
    assert body["decision"] == "would_wake"
    assert sent == []
    assert "would-wake" in caplog.text
    metrics = client.get("/api/coordination/lane-exit/metrics", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert metrics["would_wakes"] == 1
    assert metrics["wakes_sent"] == 0


def test_kill_switch_accepts_and_never_wakes(tmp_path: Path) -> None:
    client, _service, _clock, sent = _world(tmp_path, enabled=False)
    body = _post(client, _exit("off"))
    assert body.status_code == 200
    assert body.json()["accepted"] is True
    assert body.json()["decision"] == "kill_switch"
    assert sent == []


def test_webhook_503_is_retried_by_sweep_and_400_is_not(tmp_path: Path) -> None:
    clock = Clock()
    calls: list[int] = []

    def sender(url: str, headers: dict[str, str], body: bytes) -> int:
        calls.append(1)
        return 503

    service = LaneExitService(tmp_path / "a.sqlite3", config=_config(), clock=clock, sender=sender)
    app = FastAPI()
    app.dependency_overrides[get_service] = lambda: service
    app.include_router(lane_exit.router)
    client = TestClient(app)
    assert _post(client, _exit("retry")).json()["decision"] == "webhook_unavailable"
    client.post("/api/coordination/lane-exit/sweep", headers={"Authorization": f"Bearer {TOKEN}"})
    assert len(calls) == 2

    calls.clear()

    def reject(url: str, headers: dict[str, str], body: bytes) -> int:
        calls.append(1)
        return 400

    service_bad = LaneExitService(tmp_path / "b.sqlite3", config=_config(), clock=clock, sender=reject)
    app2 = FastAPI()
    app2.dependency_overrides[get_service] = lambda: service_bad
    app2.include_router(lane_exit.router)
    client2 = TestClient(app2)
    assert _post(client2, _exit("bad")).json()["decision"] == "webhook_rejected"
    client2.post("/api/coordination/lane-exit/sweep", headers={"Authorization": f"Bearer {TOKEN}"})
    assert len(calls) == 1


def test_secrets_are_not_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    client, _service, _clock, _sent = _world(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="dashboard.lane_exit"):
        assert _post(client, _exit("logged")).status_code == 200
    assert TOKEN not in caplog.text
    assert SECRET not in caplog.text


def test_atomic_lease_conflict_release_and_expiry(tmp_path: Path) -> None:
    client, service, clock, _sent = _world(tmp_path)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    claim = {
        "repo": "Runner_Dashboard",
        "item_type": "issue",
        "item_number": 4917,
        "holder": "cursor",
        "lane_id": "lane-a",
        "run_id": "run-1",
        "ttl_sec": 30,
    }
    first = client.post("/api/coordination/leases/claim", json=claim, headers=headers)
    assert first.status_code == 200
    other = dict(claim, holder="claude", run_id="run-2")
    conflict = client.post("/api/coordination/leases/claim", json=other, headers=headers)
    assert conflict.status_code == 409
    renewed = client.post(
        "/api/coordination/leases/claim", json={**claim, "lease_token": first.json()["lease_token"]}, headers=headers
    )
    assert renewed.status_code == 200
    listed = client.get("/api/coordination/leases", params={"repo": "Runner_Dashboard"}, headers=headers)
    assert listed.status_code == 200
    assert len(listed.json()["leases"]) == 1
    rel_base = {"repo": "Runner_Dashboard", "item_type": "issue", "item_number": 4917, "holder": "cursor"}
    released = client.post(
        "/api/coordination/leases/release",
        json={**rel_base, "lease_token": first.json()["lease_token"]},
        headers=headers,
    )
    assert released.status_code == 204
    second = client.post("/api/coordination/leases/claim", json=other, headers=headers)
    assert second.status_code == 200
    wrong = client.post(
        "/api/coordination/leases/release",
        json={**rel_base, "lease_token": second.json()["lease_token"]},
        headers=headers,
    )
    assert wrong.status_code == 409

    clock.t += 31
    takeover = dict(claim, holder="cursor", run_id="run-3", ttl_sec=30)
    assert client.post("/api/coordination/leases/claim", json=takeover, headers=headers).status_code == 200
    metrics = client.get("/api/coordination/lane-exit/metrics", headers=headers).json()
    assert metrics["claim_collisions"] == 1

    barrier = threading.Barrier(2)
    results: list[int] = []

    def race(holder: str) -> None:
        barrier.wait(2)
        try:
            service.claim(
                {
                    "repo": "Runner_Dashboard",
                    "item_type": "pr",
                    "head_sha": "a" * 40,
                    "item_number": 10,
                    "holder": holder,
                    "lane_id": "lane-z",
                    "run_id": holder,
                    "ttl_sec": 60,
                }
            )
            results.append(200)
        except lane_exit.LeaseConflictError:
            results.append(409)

    threads = [threading.Thread(target=race, args=(name,)) for name in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2)
    assert sorted(results) == [200, 409]


class _CensusPayload(TypedDict):
    observed_at: float
    complete: bool
    e2e_eligible: bool
    slots: list[dict[str, object]]


def _snapshot(clock: Clock, *slots: Mapping[str, object], eligible: bool = True) -> _CensusPayload:
    from coordination.lane_target import REFILL_HOST

    return {
        "observed_at": clock.t,
        "complete": True,
        "e2e_eligible": eligible,
        "slots": [
            {"host": REFILL_HOST, "lane_id": f"slot-{i}", "kind": "implementer", **row} for i, row in enumerate(slots)
        ],
    }


def _sweep(client: TestClient, snapshot: Mapping[str, object] | None = None) -> Response:
    return client.post("/api/coordination/lane-exit/sweep", json=snapshot, headers={"Authorization": f"Bearer {TOKEN}"})


def test_sweep_and_signed_exit_reconcile_the_same_observed_slots(tmp_path: Path) -> None:
    from coordination.lane_target import REFILL_HOST

    client, _, clock, sent = _world(tmp_path)
    snapshot = _snapshot(clock, {}, {"accepts_e2e": True}, {"kind": "e2e", "run_id": "a", "accepts_e2e": True})
    first = _sweep(client, snapshot).json()["inventory"]
    assert first["observed"]["active_lanes"] == 1
    assert first["refill"]["launch_kinds"] == ["implementer", "implementer"]
    _post(client, _exit("a", host=REFILL_HOST, lane_id="slot-2"))
    plan = json.loads(sent[0][2])["data"]["inventory"]
    assert plan["observed"]["active_lanes"] == 0
    assert plan["refill"]["launch_kinds"] == ["e2e", "implementer", "implementer"]
    assert _sweep(client).json()["inventory"] == plan


def test_failed_start_releases_only_its_own_run_without_waking(tmp_path: Path) -> None:
    from coordination.lane_target import REFILL_HOST

    client, _, clock, sent = _world(tmp_path)
    slot = {"run_id": "new", "starting_at": clock.t}
    assert _sweep(client, _snapshot(clock, slot)).json()["inventory"]["refill"]["to_start"] == 0
    for run, expected in (("old", 0), ("new", 1)):
        _post(client, _exit(run, host=REFILL_HOST, lane_id="slot-0", exit_code=1))
        assert _sweep(client).json()["inventory"]["refill"]["to_start"] == expected
    assert not sent


@pytest.mark.parametrize("delivery", ["sweep", "wake"])
def test_late_exit_during_refill_cannot_vacate_a_replacement(tmp_path: Path, delivery: str) -> None:
    from coordination.lane_target import REFILL_HOST
    from coordination.refill_observations import RefillCensus

    client, reader, clock, sent = _world(tmp_path)
    _, writer, other_clock, _ = _world(tmp_path)
    slot = {"accepts_e2e": True}
    first = _sweep(client, _snapshot(clock, {**slot, "run_id": "first"})).json()["inventory"]
    assert first["observed"]["active_lanes"] == 1
    assert first["launch_slots"] == []
    clock.t += 1
    other_clock.t = clock.t
    replacement = RefillCensus.model_validate(_snapshot(clock, {**slot, "run_id": "replacement"}))
    completed: list[object] = []

    def replace_before_exit_lookup(sql: str) -> None:
        if "FROM lane_exits WHERE run_id IN" in sql:
            writer.sweep(replacement)
            result = writer.record_exit(_exit("first", host=REFILL_HOST, lane_id="slot-0", exit_code=1))
            completed.append(result["accepted"])

    reader._db.set_trace_callback(replace_before_exit_lookup)
    try:
        if delivery == "sweep":
            plan = _sweep(client).json()["inventory"]
        else:
            _post(client, _exit("unrelated"))
            plan = json.loads(sent[0][2])["data"]["inventory"]
    finally:
        reader._db.set_trace_callback(None)

    # Both committed observations have an occupant. Only a mixed read invents an opening.
    assert completed == [True]
    assert not reader._db.in_transaction
    assert plan == first
    assert _sweep(client).json()["inventory"] == {**first, "observed_at": clock.t}
    writer.record_exit(_exit("replacement", host=REFILL_HOST, lane_id="slot-0", exit_code=1))
    available = _sweep(client).json()["inventory"]
    assert available["refill"]["launch_kinds"] == ["e2e"]
    assert available["launch_slots"] == ["slot-0"]


def test_inventory_read_leaves_the_callers_transaction_open(tmp_path: Path) -> None:
    from coordination.refill_observations import current_inventory

    client, service, clock, _ = _world(tmp_path)
    first = _sweep(client, _snapshot(clock, {"run_id": "live"})).json()["inventory"]
    db = service._db
    db.execute("BEGIN")
    try:
        db.execute("DELETE FROM refill_census")
        assert current_inventory(db, clock.t) == {}
        assert db.in_transaction
    finally:
        db.rollback()
    assert _sweep(client).json()["inventory"] == first


def test_invalid_stored_census_releases_the_read_snapshot(tmp_path: Path) -> None:
    from pydantic import ValidationError

    client, service, clock, _ = _world(tmp_path)
    _sweep(client, _snapshot(clock, {"run_id": "live"}))
    service._db.execute("UPDATE refill_census SET payload='{}'")
    with pytest.raises(ValidationError):
        service.sweep()
    assert not service._db.in_transaction


def test_startup_grace_expires_and_stale_inventory_is_not_reused(tmp_path: Path) -> None:
    client, _, clock, _ = _world(tmp_path)
    slot = {"run_id": "pending", "starting_at": clock.t - 299, "accepts_e2e": True}
    assert _sweep(client, _snapshot(clock, slot)).json()["inventory"]["refill"]["to_start"] == 0
    clock.t += 1
    assert _sweep(client).json()["inventory"]["refill"]["launch_kinds"] == ["e2e"]
    clock.t += 91
    assert "inventory" not in _sweep(client).json()


def test_no_e2e_reservation_without_eligible_work_or_compatible_capacity(tmp_path: Path) -> None:
    client, _, clock, _ = _world(tmp_path)
    for eligible, compatible in ((True, False), (False, True)):
        clock.t += 1
        snapshot = _snapshot(clock, {"accepts_e2e": compatible}, eligible=eligible)
        assert _sweep(client, snapshot).json()["inventory"]["refill"]["launch_kinds"] == ["implementer"]


def test_bad_or_regressing_sweeps_cannot_replace_a_fresh_snapshot(tmp_path: Path) -> None:
    client, _, clock, _ = _world(tmp_path)
    snapshot = _snapshot(clock, {"run_id": "a"})
    assert _sweep(client, snapshot).status_code == 200
    for change in (
        {"complete": False},
        {"slots": snapshot["slots"] * 2},
        {"observed_at": clock.t + 1},
        {"observed_at": clock.t - 91},
        {"slots": [{"host": "other", "lane_id": "a", "kind": "reviewer", "starting_at": clock.t}]},
    ):
        assert _sweep(client, {**snapshot, **change}).status_code == 422
    assert _sweep(client, {**snapshot, "observed_at": clock.t - 1}).status_code == 409
    assert _sweep(client).json()["inventory"]["observed"]["active_lanes"] == 1


def test_busy_host_is_online_and_e2e_takes_only_the_next_compatible_slot(tmp_path: Path) -> None:
    client, _, clock, _ = _world(tmp_path)
    busy = _snapshot(clock, {"run_id": "worker"})
    assert _sweep(client, busy).json()["inventory"]["refill"]["reason"] == "refill_at_capacity"
    clock.t += 1
    rows = [{"host": "other", "run_id": f"run-{i}"} for i in range(17)]
    snapshot = _snapshot(clock, {}, {"accepts_e2e": True}, {"accepts_e2e": True}, *rows)
    plan = _sweep(client, snapshot).json()["inventory"]
    assert plan["refill"]["launch_kinds"] == ["e2e"]
    assert plan["launch_slots"] == ["slot-1"]
    assert plan["observed_at"] == clock.t


def test_replayed_census_survives_restart_but_conflicting_replay_fails(tmp_path: Path) -> None:
    client, _, clock, _ = _world(tmp_path)
    snapshot = _snapshot(clock, {"run_id": "worker"})
    first = _sweep(client, snapshot).json()["inventory"]
    restarted, _, _, _ = _world(tmp_path)
    assert _sweep(restarted, snapshot).json()["inventory"] == first
    assert _sweep(restarted, _snapshot(clock, {})).status_code == 409
    assert _sweep(restarted, _snapshot(clock, {"run_id": "a"}, {"run_id": "a"})).status_code == 422
