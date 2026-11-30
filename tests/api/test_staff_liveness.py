"""Scheduled-role liveness (epic #1192, issue #1209).

The state machine is driven with a frozen clock over a seeded temp run store
and an in-memory scheduler state; the routes are exercised through the staff
router with the auth dependencies overridden; the hub merge uses fake peers.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fleet_events import EventStore, FleetEvent
from staff import adapters as adapters_mod
from staff import fleet as fleet_mod
from staff import liveness as liveness_mod
from staff import roles as roles_mod
from staff import runner as runner_mod
from staff import runner_registry
from staff import store as store_mod

NOW = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
LA = ZoneInfo("America/Los_Angeles")
DAY = 86400


def _roles() -> dict[str, roles_mod.RoleSpec]:
    return {
        "night-watch": roles_mod.parse_role({"name": "night-watch", "providers": ["claude"], "schedule": "0 22 * * *"}),
        "hourly": roles_mod.parse_role({"name": "hourly", "providers": ["claude"], "schedule": "0 * * * *"}),
        "manual": roles_mod.parse_role({"name": "manual", "providers": ["claude"]}),
        "retired": roles_mod.parse_role(
            {"name": "retired", "providers": ["claude"], "schedule": "0 1 * * *", "retired": True}
        ),
    }


def _iso(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _run(store: store_mod.RunStore, role: str, status: str, age_seconds: int, run_id: str) -> None:
    when = NOW - timedelta(seconds=age_seconds)
    ended = _iso(when) if status not in store_mod.ACTIVE_STATUSES else None
    rec = store_mod.RunRecord(
        id=run_id, role=role, provider="claude", model=None, machine="Desk", repo="", target_kind="prompt",
        target_ref="", prompt="x", status=status, created_at=_iso(when), ended_at=ended,
    )  # fmt: skip
    store.create_run(rec)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[store_mod.RunStore]:
    s = store_mod.RunStore(tmp_path / "runs.sqlite3")
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _fresh_debounce() -> Iterator[None]:
    liveness_mod.reset_dead_notifications()
    yield
    liveness_mod.reset_dead_notifications()


# ── pure function ────────────────────────────────────────────────────────
@pytest.mark.unit
def test_expected_interval_uses_max_gap_between_consecutive_fires() -> None:
    assert liveness_mod.expected_interval_seconds("0 22 * * *", NOW) == DAY
    assert liveness_mod.expected_interval_seconds("0 * * * *", NOW) == 3600
    la = ZoneInfo("America/Los_Angeles")
    evening = datetime(2026, 10, 23, 18, 10, tzinfo=la)
    assert liveness_mod.expected_interval_seconds("0 6,23 * * *", evening, "America/Los_Angeles") == 17 * 3600
    assert liveness_mod.expected_interval_seconds("not a cron", NOW) is None


@pytest.mark.unit
def test_barb_schedule_does_not_false_late_after_morning_success(store: store_mod.RunStore) -> None:
    """Regression: Barb 6:02 AM success must stay ``ok`` at 6:10 PM (#2671)."""
    la = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 10, 23, 18, 10, tzinfo=la)
    roles = {
        "barb": roles_mod.parse_role({"name": "barb", "providers": ["claude"], "schedule": "0 6,23 * * *"}),
    }
    success_at = datetime(2026, 10, 23, 6, 2, tzinfo=la)
    age = int((now - success_at).total_seconds())
    rec = store_mod.RunRecord(
        id="b1",
        role="barb",
        provider="claude",
        model=None,
        machine="Desk",
        repo="",
        target_kind="prompt",
        target_ref="",
        prompt="x",
        status="succeeded",
        created_at=success_at.isoformat(),
        ended_at=success_at.isoformat(),
    )
    store.create_run(rec)
    row = liveness_mod.compute_liveness(roles, store, {}, now, "America/Los_Angeles")[0]
    assert row["status"] == "ok"
    assert row["age_seconds"] == age


# ── run window (#4760) ───────────────────────────────────────────────────
_WATCH = {
    "name": "fleet-watch",
    "providers": ["claude"],
    "schedule": "*/30 * * * *",
    "window": {"start": "07:00", "end": "22:00"},
}


def _watch_roles() -> dict[str, roles_mod.RoleSpec]:
    return {"fleet-watch": roles_mod.parse_role(_WATCH)}


def _success_at(store: store_mod.RunStore, role: str, when: datetime, run_id: str = "s1") -> None:
    stamp = when.isoformat()
    store.create_run(
        store_mod.RunRecord(
            id=run_id,
            role=role,
            provider="claude",
            model=None,
            machine="Desk",
            repo="",
            target_kind="prompt",
            target_ref="",
            prompt="x",
            status="succeeded",
            created_at=stamp,
            ended_at=stamp,
        )
    )


@pytest.mark.unit
def test_paused_outside_run_window_is_not_dead_or_late(store: store_mod.RunStore) -> None:
    """Regression #4760: slots the scheduler skips as outside the run window must not page.

    fleet-watch (``*/30 * * * *``, window 07:00-22:00) succeeded on its last in-window
    slot at 21:30 PT and was flagged ``dead`` at 00:10 PT, 2h40m of *closed* time later.
    """
    last_slot = datetime(2026, 11, 28, 21, 30, tzinfo=LA)
    _success_at(store, "fleet-watch", last_slot)
    now = datetime(2026, 11, 29, 0, 10, tzinfo=LA)
    assert int((now - last_slot).total_seconds()) > 3 * 1800  # wall clock alone would say dead
    row = liveness_mod.compute_liveness(_watch_roles(), store, {}, now, "America/Los_Angeles")[0]
    assert row["status"] == "ok"
    assert row["age_seconds"] == 1800  # only 21:30 -> 22:00 was time the role could run
    assert liveness_mod.alerts([row]) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (8, 30, "ok"),  # 30m of open time <= 1.5 intervals
        (9, 15, "late"),  # 45m > 1.5 intervals
        (10, 0, "dead"),  # 2h > 3 intervals
    ],
)
def test_missed_in_window_slots_still_alert_while_the_window_is_open(
    store: store_mod.RunStore, hour: int, minute: int, expected: str
) -> None:
    """The window is a pause, not an amnesty: open-time misses must still escalate."""
    opened = datetime(2026, 11, 28, 8, 0, tzinfo=LA)
    _success_at(store, "fleet-watch", opened)
    now = datetime(2026, 11, 28, hour, minute, tzinfo=LA)
    row = liveness_mod.compute_liveness(_watch_roles(), store, {}, now, "America/Los_Angeles")[0]
    assert row["status"] == expected
    assert row["age_seconds"] == int((now - opened).total_seconds())


@pytest.mark.unit
def test_closed_hours_do_not_count_towards_the_retired_cutoff(store: store_mod.RunStore) -> None:
    """A windowed role still ages out, but only by the time it was allowed to run."""
    last = datetime(2026, 11, 20, 21, 30, tzinfo=LA)
    _success_at(store, "fleet-watch", last)
    now = datetime(2026, 11, 29, 0, 10, tzinfo=LA)
    row = liveness_mod.compute_liveness(_watch_roles(), store, {}, now, "America/Los_Angeles")[0]
    # 1800s left on the 20th plus eight full 07:00-22:00 days; the 29th has not opened yet.
    assert row["age_seconds"] == 1800 + 8 * 15 * 3600
    assert row["status"] == "retired"


@pytest.mark.unit
def test_fired_but_never_succeeded_keeps_its_dead_signal_while_paused(store: store_mod.RunStore) -> None:
    """Deliberate scope limit: a role that fired and never succeeded stays ``dead`` even paused.

    Suppression covers missed *time*, not a failed attempt that has yet to produce a success.
    """
    fired = datetime(2026, 11, 28, 21, 30, tzinfo=LA)
    state = {"fleet-watch": {"cursor": fired.isoformat(), "last_fired": fired.isoformat()}}
    now = datetime(2026, 11, 29, 0, 10, tzinfo=LA)
    row = liveness_mod.compute_liveness(_watch_roles(), store, state, now, "America/Los_Angeles")[0]
    assert row["status"] == "dead"


@pytest.mark.unit
def test_windowless_role_age_is_unchanged(store: store_mod.RunStore) -> None:
    """No window, no change: open-window time is exactly the wall-clock gap."""
    roles = {"hourly": roles_mod.parse_role({"name": "hourly", "providers": ["claude"], "schedule": "0 * * * *"})}
    _success_at(store, "hourly", NOW - timedelta(seconds=7200))
    row = liveness_mod.compute_liveness(roles, store, {}, NOW)[0]
    assert row["status"] == "late" and row["age_seconds"] == 7200


@pytest.mark.unit
def test_only_dispatchable_scheduled_roles_are_reported(store: store_mod.RunStore) -> None:
    rows = liveness_mod.compute_liveness(_roles(), store, {}, NOW)
    assert [r["role"] for r in rows] == ["hourly", "night-watch"]
    assert all(r["status"] == "never" for r in rows)
    assert rows[1]["expected_interval_seconds"] == DAY and rows[1]["next_fire"] is not None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("age_seconds", "expected"),
    [
        (3600, "ok"),
        (int(1.5 * DAY), "ok"),
        (int(1.5 * DAY) + 1, "late"),
        (3 * DAY, "late"),
        (3 * DAY + 1, "dead"),
        (10 * DAY, "dead"),
        (10 * DAY + 1, "retired"),
    ],
)
def test_last_success_age_drives_ok_late_dead_retired(
    store: store_mod.RunStore, age_seconds: int, expected: str
) -> None:
    _run(store, "night-watch", "succeeded", age_seconds, "s1")
    _run(store, "night-watch", "failed", 60, "f1")  # a newer failure does not reset the clock
    row = next(r for r in liveness_mod.compute_liveness(_roles(), store, {}, NOW) if r["role"] == "night-watch")
    assert row["status"] == expected
    assert row["age_seconds"] == age_seconds
    assert row["last_success"] == _iso(NOW - timedelta(seconds=age_seconds)).replace("Z", "+00:00")
    assert row["last_attempt"] == _iso(NOW - timedelta(seconds=60)).replace("Z", "+00:00")


@pytest.mark.unit
def test_fired_but_never_succeeded_is_dead_unless_attempt_still_active(store: store_mod.RunStore) -> None:
    state = {"night-watch": {"cursor": _iso(NOW), "last_fired": _iso(NOW - timedelta(minutes=5))}}
    row = liveness_mod.compute_liveness(_roles(), store, state, NOW)[1]
    assert row["status"] == "dead" and row["last_fired"] is not None and row["last_success"] is None
    _run(store, "night-watch", "running", 120, "r1")
    row = liveness_mod.compute_liveness(_roles(), store, state, NOW)[1]
    assert row["status"] == "late"
    _run(store, "night-watch", "failed", 30, "f1")
    assert liveness_mod.compute_liveness(_roles(), store, state, NOW)[1]["status"] == "dead"


@pytest.mark.unit
def test_fired_but_never_succeeded_retires_after_ten_intervals(store: store_mod.RunStore) -> None:
    """Regression #3315: a role whose scheduling moved to another node (leader election)

    must stop paging forever just because this node's stale ``last_fired`` is old.
    """
    state = {"night-watch": {"cursor": _iso(NOW), "last_fired": _iso(NOW - timedelta(days=10, seconds=1))}}
    row = liveness_mod.compute_liveness(_roles(), store, state, NOW)[1]
    assert row["status"] == "retired"


@pytest.mark.unit
def test_load_scheduler_state_tolerates_missing_and_bad_files(tmp_path: Path) -> None:
    assert liveness_mod.load_scheduler_state(tmp_path / "missing.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert liveness_mod.load_scheduler_state(bad) == {}
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"night-watch": {"last_fired": "x"}, "junk": 1}), encoding="utf-8")
    assert liveness_mod.load_scheduler_state(good) == {"night-watch": {"last_fired": "x"}}


# ── fleet event on dead ──────────────────────────────────────────────────
@pytest.mark.unit
def test_fleet_event_accepts_staff_role_dead_kind() -> None:
    ev = FleetEvent(ts=1, severity="warning", kind="staff_role_dead", title="x", node="Desk")
    assert ev.to_dict()["kind"] == "staff_role_dead"


@pytest.mark.unit
def test_retired_rows_are_excluded_from_alerts_and_do_not_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    events = EventStore(capacity=10)
    monkeypatch.setattr(liveness_mod, "get_event_store", lambda: events)
    rows: list[dict[str, Any]] = [
        {"role": "night-watch", "status": "retired", "schedule": "0 22 * * *", "last_success": None},
        {"role": "hourly", "status": "dead", "schedule": "0 * * * *", "last_success": None},
    ]
    assert liveness_mod.alerts(rows, "node-a") == [
        {"role": "hourly", "status": "dead", "schedule": "0 * * * *", "last_success": None, "machine": "node-a"}
    ]
    assert liveness_mod.notify_dead(rows, "node-a", clock=1_000_000.0) == ["hourly"]


@pytest.mark.unit
def test_notify_dead_records_one_event_per_role_per_six_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    events = EventStore(capacity=10)
    monkeypatch.setattr(liveness_mod, "get_event_store", lambda: events)
    rows: list[dict[str, Any]] = [
        {"role": "night-watch", "status": "dead", "schedule": "0 22 * * *", "last_success": None},
        {"role": "hourly", "status": "late", "schedule": "0 * * * *", "last_success": None},
    ]
    t0 = 1_000_000.0
    assert liveness_mod.notify_dead(rows, "Desk", clock=t0) == ["night-watch"]
    assert liveness_mod.notify_dead(rows, "Desk", clock=t0 + 5 * 3600) == []
    assert liveness_mod.notify_dead(rows, "Desk", clock=t0 + 6 * 3600) == ["night-watch"]
    recorded = events.recent()
    assert len(recorded) == 2
    assert recorded[0].kind == "staff_role_dead" and recorded[0].severity == "warning"
    assert recorded[0].node == "Desk" and "night-watch" in recorded[0].title


# ── suppression for disabled schedulers / foreign placements (#4808) ─────
@pytest.mark.unit
def test_alert_suppressed_roles_covers_whole_node_when_scheduler_disabled() -> None:
    """A worker with ``STAFF_SCHEDULER_ENABLED=0`` owns no schedule: every
    scheduled dispatchable role's rows here are history, not liveness."""
    suppressed = liveness_mod.alert_suppressed_roles(_roles(), "Desk", False, {})
    assert suppressed == frozenset({"hourly", "night-watch"})


@pytest.mark.unit
def test_alert_suppressed_roles_only_foreign_placement_home() -> None:
    roles = _roles()
    assert liveness_mod.alert_suppressed_roles(roles, "Desk", True, {"night-watch": "hub-a"}) == frozenset(
        {"night-watch"}
    )
    assert liveness_mod.alert_suppressed_roles(roles, "Desk", True, {"night-watch": "Desk"}) == frozenset()
    assert liveness_mod.alert_suppressed_roles(roles, "Desk", True, {}) == frozenset()


@pytest.mark.unit
def test_suppressed_node_returns_zero_alerts_enabled_node_keeps_detection(store: store_mod.RunStore) -> None:
    stale_fired = _iso(NOW - timedelta(days=5)).replace("Z", "+00:00")
    state = {"night-watch": {"cursor": stale_fired, "last_fired": stale_fired}}
    roles = _roles()

    rows = liveness_mod.compute_liveness(roles, store, state, NOW)
    assert liveness_mod.alerts(rows, "Desk")  # enabled node: full detection preserved

    suppressed = liveness_mod.alert_suppressed_roles(roles, "Desk", False, {})
    quiet = liveness_mod.compute_liveness(roles, store, state, NOW, alert_suppressed=suppressed)
    assert quiet == []
    assert liveness_mod.alerts(quiet, "node-b") == []


@pytest.mark.unit
def test_foreign_placement_drops_only_that_role_and_keeps_local_alerts(store: store_mod.RunStore) -> None:
    nw_fired = _iso(NOW - timedelta(days=5)).replace("Z", "+00:00")  # dead: 5d in (3d, 10d)
    hourly_fired = _iso(NOW - timedelta(hours=5)).replace("Z", "+00:00")  # dead: 5h in (3h, 10h)
    state = {
        "night-watch": {"cursor": nw_fired, "last_fired": nw_fired},
        "hourly": {"cursor": hourly_fired, "last_fired": hourly_fired},
    }
    roles = _roles()
    suppressed = liveness_mod.alert_suppressed_roles(roles, "Desk", True, {"night-watch": "hub-a"})
    rows = liveness_mod.compute_liveness(roles, store, state, NOW, alert_suppressed=suppressed)
    assert [r["role"] for r in rows] == ["hourly"]
    assert [(a["role"], a["status"]) for a in liveness_mod.alerts(rows, "Desk")] == [("hourly", "dead")]


@pytest.mark.unit
def test_suppressed_roles_do_not_page_staff_role_dead(
    store: store_mod.RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = EventStore(capacity=10)
    monkeypatch.setattr(liveness_mod, "get_event_store", lambda: events)
    stale_fired = _iso(NOW - timedelta(days=5)).replace("Z", "+00:00")
    state = {"night-watch": {"cursor": stale_fired, "last_fired": stale_fired}}
    roles = _roles()

    assert liveness_mod.notify_dead(
        liveness_mod.compute_liveness(roles, store, state, NOW), "Desk", clock=1_000_000.0
    ) == ["night-watch"]
    liveness_mod.reset_dead_notifications()

    suppressed = liveness_mod.alert_suppressed_roles(roles, "Desk", False, {})
    quiet = liveness_mod.compute_liveness(roles, store, state, NOW, alert_suppressed=suppressed)
    assert liveness_mod.notify_dead(quiet, "node-b", clock=2_000_000.0) == []
    assert [e.kind for e in events.recent() if e.node == "node-b"] == []


# ── hub aggregation ──────────────────────────────────────────────────────
def _board(machine: str, liveness: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "machine": machine,
        "running": [],
        "queued": [],
        "recent": [],
        "spend_today_usd": {},
        "providers": {"claude": True},
        "liveness": liveness or [],
    }


@pytest.mark.unit
async def test_aggregate_board_carries_liveness_and_alerts_from_online_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    dead = {"role": "night-watch", "status": "dead"}
    ok = {"role": "hourly", "status": "ok"}

    async def fake_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
        if "og:" in url:
            return _board("node-b", [dead, ok])
        raise ConnectionError("boom")

    monkeypatch.setattr(fleet_mod, "get_json", fake_get)
    merged = await fleet_mod.aggregate_board(
        _board("Desk", [{"role": "hourly", "status": "late"}]),
        {"node-b": "http://og:8321", "node-a": "http://ct:8321"},
    )
    assert merged["machines"]["node-b"]["liveness"] == [dead, ok]
    assert merged["liveness_alerts"] == [
        {"role": "hourly", "status": "late", "machine": "Desk"},
        {"role": "night-watch", "status": "dead", "machine": "node-b"},
    ]


# ── routes ───────────────────────────────────────────────────────────────
@pytest.fixture
def staff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[runner_mod.StaffRunner]:
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "runs.sqlite3"))
    monkeypatch.setenv("STAFF_ROLES_DIR", str(tmp_path / "no-roles"))
    monkeypatch.setenv("STAFF_WORKTREES_ROOT", str(tmp_path / "wt"))
    monkeypatch.setenv("STAFF_SCHEDULE_STATE", str(tmp_path / "state.json"))
    # hermetic (#4808): never read this host's real placement/pause files
    monkeypatch.setenv("STAFF_SCHEDULE_PLACEMENTS_FILE", str(tmp_path / "placements.json"))
    monkeypatch.setenv("STAFF_SCHEDULER_PAUSE_STATE", str(tmp_path / "pause.json"))
    fake = adapters_mod.ProviderAdapter(
        provider_id="claude", label="Fake claude", executable=sys.executable, argv=("-c", "pass"), json_lines=True
    )
    store_mod.reset_store()
    runner_mod.reset_runner()
    adapters = {**adapters_mod.ADAPTERS, "claude": fake}
    r = runner_mod.StaffRunner(store=store_mod.RunStore(tmp_path / "runs.sqlite3"), adapters=adapters, machine="Desk")
    monkeypatch.setattr(r, "roles", _roles)
    monkeypatch.setattr(runner_registry, "_runner", r)
    yield r
    store_mod.reset_store()
    runner_mod.reset_runner()


@pytest.fixture
def client(staff: runner_mod.StaffRunner) -> Iterator[TestClient]:
    from identity import require_fleet_peer, require_orchestrator_peer  # noqa: PLC0415
    from routers import staff as staff_router  # noqa: PLC0415

    app = FastAPI()
    app.include_router(staff_router.router)
    app.dependency_overrides[require_fleet_peer] = lambda: "test-peer"
    app.dependency_overrides[require_orchestrator_peer] = lambda: "test-orchestrator"
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.mark.unit
def test_board_and_summary_expose_liveness(
    client: TestClient, staff: runner_mod.StaffRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fleet_mod, "peer_nodes", lambda: {})
    events = EventStore(capacity=10)
    monkeypatch.setattr(liveness_mod, "get_event_store", lambda: events)
    stale = _iso(datetime.now(UTC) - timedelta(days=5)).replace("Z", "+00:00")
    (tmp_path / "state.json").write_text(
        json.dumps({"night-watch": {"cursor": stale, "last_fired": stale}}),
        encoding="utf-8",
    )
    board = client.get("/api/staff/board").json()
    by_role = {r["role"]: r for r in board["liveness"]}
    assert set(by_role) == {"hourly", "night-watch"}
    assert by_role["hourly"]["status"] == "never"
    assert by_role["night-watch"]["status"] == "dead"
    assert [e.kind for e in events.recent()] == ["staff_role_dead"]
    summary = client.get("/api/staff/summary").json()
    assert [(a["role"], a["status"], a["machine"]) for a in summary["liveness_alerts"]] == [
        ("night-watch", "dead", "Desk")
    ]
    assert "holds" in summary and "roles" in summary  # existing keys untouched


@pytest.mark.unit
def test_disabled_scheduler_node_reports_no_liveness_rows_or_alerts(
    client: TestClient, staff: runner_mod.StaffRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression #4808: ``STAFF_SCHEDULER_ENABLED=0`` must not leave phantom late/dead
    alerts in /api/staff/summary from this node's historical runs."""
    monkeypatch.setenv("STAFF_SCHEDULER_ENABLED", "0")
    monkeypatch.setattr(fleet_mod, "peer_nodes", lambda: {})
    events = EventStore(capacity=10)
    monkeypatch.setattr(liveness_mod, "get_event_store", lambda: events)
    stale = _iso(datetime.now(UTC) - timedelta(days=5)).replace("Z", "+00:00")
    (tmp_path / "state.json").write_text(
        json.dumps({"night-watch": {"cursor": stale, "last_fired": stale}}),
        encoding="utf-8",
    )
    board = client.get("/api/staff/board").json()
    assert board["liveness"] == []
    assert board["scheduler"]["enabled"] is False
    summary = client.get("/api/staff/summary").json()
    assert summary["liveness_alerts"] == []
    assert [e.kind for e in events.recent()] == []


@pytest.mark.unit
def test_placement_home_elsewhere_silences_only_that_role_on_the_board(
    client: TestClient, staff: runner_mod.StaffRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enabled node, one role placed on a peer: the peer-owned role goes quiet,
    the locally-owned role keeps alerting (#4808)."""
    monkeypatch.setenv("STAFF_SCHEDULER_ENABLED", "1")
    monkeypatch.setattr(fleet_mod, "peer_nodes", lambda: {})
    events = EventStore(capacity=10)
    monkeypatch.setattr(liveness_mod, "get_event_store", lambda: events)
    (tmp_path / "placements.json").write_text(json.dumps({"night-watch": "hub-a"}), encoding="utf-8")
    stale = _iso(datetime.now(UTC) - timedelta(days=5)).replace("Z", "+00:00")
    (tmp_path / "state.json").write_text(
        json.dumps({"night-watch": {"cursor": stale, "last_fired": stale}}),
        encoding="utf-8",
    )
    board = client.get("/api/staff/board").json()
    assert {r["role"] for r in board["liveness"]} == {"hourly"}
    summary = client.get("/api/staff/summary").json()
    assert summary["liveness_alerts"] == []
    assert [e.kind for e in events.recent()] == []
