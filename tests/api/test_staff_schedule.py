"""Staff Hub scheduler, run windows, holds and budgets (epic #1192, issue #1196).

No subprocess is ever launched: a fake runner records ``submit`` calls and
writes a ``queued`` row into a temp run store; the scheduler is driven with a
frozen clock through ``tick(now)``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from staff import budget as budget_mod
from staff import holds as holds_mod
from staff import roles as roles_mod
from staff import scheduler as scheduler_mod
from staff import store as store_mod
from staff.runner import RunRequest
from staff.schedule import in_window, next_fire, open_seconds, parse_cron

LA = ZoneInfo("America/Los_Angeles")
_XHR = {"X-Requested-With": "XMLHttpRequest"}


def _la(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=LA)


# ── cron ─────────────────────────────────────────────────────────────────
@pytest.mark.unit
def test_parse_cron_star_lists_ranges_steps_and_names() -> None:
    spec = parse_cron("*/15 22,6 1-3 jan,mar sun-tue")
    assert spec.minutes == frozenset({0, 15, 30, 45})
    assert spec.hours == frozenset({6, 22})
    assert spec.days == frozenset({1, 2, 3})
    assert spec.months == frozenset({1, 3})
    assert spec.weekdays == frozenset({0, 1, 2})
    assert parse_cron("0 0 * * 7").weekdays == frozenset({0})  # 7 == Sunday
    assert parse_cron("5/20 * * * *").minutes == frozenset({5, 25, 45})
    assert not parse_cron("* * * * *").days_restricted


@pytest.mark.unit
@pytest.mark.parametrize(
    "expr",
    [
        "",
        "0 22 * *",
        "60 * * * *",
        "0 24 * * *",
        "0 0 0 * *",
        "0 0 * 13 *",
        "0 0 * * 8",
        "a b c d e",
        "10-5 * * * *",
        "*/0 * * * *",
        "0 22 * * * *",
    ],
)
def test_parse_cron_rejects_bad_input(expr: str) -> None:
    with pytest.raises(ValueError):
        parse_cron(expr)


@pytest.mark.unit
def test_next_fire_is_strictly_after_and_in_zone() -> None:
    after = _la(2026, 9, 22, 22, 0, 0)
    nxt = next_fire("0 22 * * *", after)
    assert nxt == _la(2026, 9, 23, 22, 0) and nxt.tzinfo is not None
    assert next_fire("0 22 * * *", _la(2026, 9, 22, 21, 59, 30)) == _la(2026, 9, 22, 22, 0)
    # a naive ``after`` is interpreted in the role zone; a UTC one is converted
    assert next_fire("0 22 * * *", datetime(2026, 9, 22, 21, 0)) == _la(2026, 9, 22, 22, 0)
    utc_after = datetime(2026, 9, 23, 4, 30, tzinfo=ZoneInfo("UTC"))  # 21:30 LA
    assert next_fire("0 22 * * *", utc_after) == _la(2026, 9, 22, 22, 0)


@pytest.mark.unit
def test_next_fire_weekday_dom_or_semantics_and_month_rollover() -> None:
    # dom OR dow when both restricted: 2026-10-01 is a Thursday, the 15th is a Thursday too
    nxt = next_fire("0 9 15 * thu", _la(2026, 9, 30, 12))
    assert nxt == _la(2026, 10, 1, 9, 0)
    # only dow restricted: next Monday
    assert next_fire("30 8 * * mon", _la(2026, 9, 22, 12)).weekday() == 0
    # month rollover across the year boundary
    assert next_fire("0 0 1 1 *", _la(2026, 9, 22)) == _la(2027, 1, 1, 0, 0)
    with pytest.raises(ValueError):
        next_fire("0 0 31 2 *", _la(2026, 1, 1))


@pytest.mark.unit
def test_next_fire_across_dst_transition_keeps_wall_clock() -> None:
    # 2026-11-01 02:00 PDT → PST; a 22:00 schedule still fires at 22:00 wall clock
    nxt = next_fire("0 22 * * *", _la(2026, 10, 31, 23))
    assert (nxt.hour, nxt.minute) == (22, 0) and nxt.date().isoformat() == "2026-11-01"
    assert nxt.utcoffset() == timedelta(hours=-8)


# ── windows ──────────────────────────────────────────────────────────────
@pytest.mark.unit
def test_in_window_overnight_daytime_and_open() -> None:
    night = {"start": "22:00", "end": "06:00"}
    assert in_window(night, _la(2026, 9, 22, 22, 0))
    assert in_window(night, _la(2026, 9, 22, 23, 59))
    assert in_window(night, _la(2026, 9, 23, 2, 30))
    assert not in_window(night, _la(2026, 9, 23, 6, 0))
    assert not in_window(night, _la(2026, 9, 22, 12, 0))
    assert not in_window(night, _la(2026, 9, 22, 21, 59))
    day = {"start": "09:00", "end": "17:00"}
    assert in_window(day, _la(2026, 9, 22, 9, 0)) and not in_window(day, _la(2026, 9, 22, 17, 0))
    assert in_window(None, _la(2026, 9, 22, 3)) and in_window({"start": "", "end": ""}, _la(2026, 9, 22, 3))
    assert in_window({"start": "08:00", "end": "08:00"}, _la(2026, 9, 22, 3))
    # UTC input is converted to the role zone: 05:00Z on the 23rd is 22:00 LA on the 22nd
    assert in_window(night, datetime(2026, 9, 23, 5, 0, tzinfo=ZoneInfo("UTC")))
    with pytest.raises(ValueError):
        in_window({"start": "22", "end": "06:00"}, _la(2026, 9, 22))


# ── open-window accounting ───────────────────────────────────────────────
@pytest.mark.unit
def test_open_seconds_counts_only_the_time_the_window_is_open() -> None:
    day = {"start": "08:00", "end": "18:00"}
    # 21:00 -> 09:00 the next day is 12 wall-clock hours but only one open hour.
    assert open_seconds(_la(2026, 9, 22, 21, 0), _la(2026, 9, 23, 9, 0), day) == 3600
    # Fully inside the window it is the plain wall-clock gap.
    assert open_seconds(_la(2026, 9, 22, 9, 0), _la(2026, 9, 22, 11, 30), day) == 9000
    # Fully inside the closed band it is zero.
    assert open_seconds(_la(2026, 9, 22, 19, 0), _la(2026, 9, 23, 3, 0), day) == 0


@pytest.mark.unit
def test_open_seconds_overnight_window_stays_open_across_midnight() -> None:
    night = {"start": "22:00", "end": "06:00"}
    assert open_seconds(_la(2026, 9, 22, 20, 0), _la(2026, 9, 22, 23, 30), night) == 5400
    assert open_seconds(_la(2026, 9, 22, 23, 0), _la(2026, 9, 23, 2, 0), night) == 10800
    # One full day of a 22:00-06:00 window holds eight open hours, split across midnight.
    assert open_seconds(_la(2026, 9, 22, 12, 0), _la(2026, 9, 23, 12, 0), night) == 28800


@pytest.mark.unit
def test_open_seconds_open_window_is_the_wall_clock_gap() -> None:
    start, end = _la(2026, 9, 22, 3, 0), _la(2026, 9, 23, 19, 30)
    wall = int((end - start).total_seconds())
    assert open_seconds(start, end, None) == wall
    assert open_seconds(start, end, {"start": "", "end": ""}) == wall
    assert open_seconds(start, end, {"start": "08:00", "end": "08:00"}) == wall
    assert open_seconds(end, start, {"start": "08:00", "end": "18:00"}) == 0


@pytest.mark.unit
def test_open_seconds_agrees_with_the_shared_in_window_check() -> None:
    """Contract (DRY): the integral and the point check cannot disagree on what is open."""
    step = timedelta(minutes=10)
    for window in ({"start": "08:00", "end": "18:00"}, {"start": "22:00", "end": "06:00"}, None):
        start, end = _la(2026, 9, 20, 5, 0), _la(2026, 9, 25, 19, 0)
        # Sum whole 10-minute buckets whose midpoint is open. Hour-aligned bounds never
        # land on a midpoint, so each bucket is unambiguously open or closed.
        sampled = 0
        cursor = start
        while cursor + step <= end:
            if in_window(window, cursor + step / 2, "America/Los_Angeles"):
                sampled += int(step.total_seconds())
            cursor += step
        assert open_seconds(start, end, window) == sampled


# ── holds ────────────────────────────────────────────────────────────────
def _roles() -> dict[str, roles_mod.RoleSpec]:
    return {
        "night-watch": roles_mod.parse_role(
            {
                "name": "night-watch",
                "providers": ["fake"],
                "schedule": "0 22 * * *",
                "window": {"start": "22:00", "end": "06:00"},
                "repos": ["UpstreamDrift"],
                "budget": {"usd_per_run": 3, "usd_per_day": 15},
                "holds": ["no bulk stale-queue cancel", "never merge"],
            }
        ),
        "steward": roles_mod.parse_role({"name": "steward", "providers": ["fake"], "holds": ["Never merge"]}),
        "ad-hoc": roles_mod.parse_role({"name": "ad-hoc", "providers": ["fake"]}),
    }


def _issue_remediator_role(repos: list[str]) -> roles_mod.RoleSpec:
    return roles_mod.parse_role(
        {
            "name": "issue-remediator",
            "providers": ["fake"],
            "schedule": "0 22 * * *",
            "window": {"start": "22:00", "end": "06:00"},
            "repos": repos,
            "permissions": {"open_pr": True},
            "budget": {"usd_per_run": 3, "usd_per_day": 15},
        }
    )


@pytest.mark.unit
def test_holds_seed_from_roles_persist_and_replace(tmp_path: Path) -> None:
    path = tmp_path / "cfg" / "staff_holds.json"
    holds = holds_mod.HoldsList(path, roles_loader=_roles)
    seeded = holds.load()
    assert path.exists()
    by_text = {h.text: h for h in seeded}
    assert set(by_text) == {"no bulk stale-queue cancel", "never merge"}
    assert by_text["never merge"].applies_to == ["night-watch", "steward"]  # merged case-insensitively
    assert all(h.active and h.id.startswith("hold-") for h in seeded)
    # second load reads the file, not the roles
    assert [h.id for h in holds_mod.HoldsList(path, roles_loader=dict).load()] == [h.id for h in seeded]
    replaced = holds.replace([{"text": "freeze deploys", "applies_to": ["*"], "lifted_when": "after #1201"}])
    assert len(replaced) == 1 and replaced[0].lifted_when == "after #1201"
    assert json.loads(path.read_text(encoding="utf-8"))["holds"][0]["text"] == "freeze deploys"
    with pytest.raises(ValueError):
        holds.replace([{"text": ""}])
    with pytest.raises(ValueError):
        holds.replace([{"id": "x", "text": "a"}, {"id": "x", "text": "b"}])
    path.write_text("{not json", encoding="utf-8")
    corrupt_loaded = holds.load()
    assert len(corrupt_loaded) == 1 and corrupt_loaded[0].id == holds_mod.FAIL_CLOSED_HOLD_ID


@pytest.mark.unit
def test_hold_matches_role_star_repo_and_inactive() -> None:
    star = holds_mod.Hold(id="h1", text="freeze", applies_to=["*"])
    role = holds_mod.Hold(id="h2", text="x", applies_to=["night-watch"])
    repo = holds_mod.Hold(id="h3", text="y", applies_to=["repo:Tools"])
    off = holds_mod.Hold(id="h4", text="z", applies_to=["*"], active=False)
    assert holds_mod.matches(star, "anything")
    assert holds_mod.matches(role, "night-watch") and not holds_mod.matches(role, "steward")
    assert holds_mod.matches(repo, "steward", "Tools") and not holds_mod.matches(repo, "steward", "UpstreamDrift")
    assert not holds_mod.matches(off, "night-watch")


# ── guardrail vs schedule kind (#1726) ──────────────────────────────────────
@pytest.mark.unit
def test_seeded_holds_are_guardrails_and_never_block_scheduling(tmp_path: Path) -> None:
    """Owner decision (#1726): seeded role-file holds are guardrails, kept in the role prompt

    and shown as standing rules, but they never block the scheduler.
    """
    path = tmp_path / "cfg" / "staff_holds.json"
    holds = holds_mod.HoldsList(path, roles_loader=_roles)
    seeded = holds.load()
    assert {h.text: h.kind for h in seeded} == {"no bulk stale-queue cancel": "guardrail", "never merge": "guardrail"}
    # never blocks, even though it matches the role
    assert holds.blocking("night-watch") is None
    assert holds.blocking("steward") is None
    # but it is still visible via load() for the role prompt / holds tab / briefing
    assert any(h.text == "never merge" and h.active for h in holds.load())


@pytest.mark.unit
def test_hold_created_via_api_or_action_is_schedule_kind_and_blocks(tmp_path: Path) -> None:
    """A hold with no seed match (created via the Holds tab / API / staff.hold action) blocks."""
    holds = holds_mod.HoldsList(tmp_path / "staff_holds.json", roles_loader=_roles)
    holds.replace([{"text": "freeze deploys", "applies_to": ["night-watch"]}])
    saved = holds.load()
    assert saved[0].kind == "schedule"
    blocker = holds.blocking("night-watch")
    assert blocker is not None and blocker.text == "freeze deploys"
    # an explicit kind always wins over the default
    holds.replace([{"text": "guarded note", "applies_to": ["night-watch"], "kind": "guardrail"}])
    assert holds.load()[0].kind == "guardrail"
    assert holds.blocking("night-watch") is None


@pytest.mark.unit
def test_legacy_persisted_seeded_hold_migrates_to_guardrail_on_load(tmp_path: Path) -> None:
    """Existing live holds seeded before #1726 (no ``kind`` field) become guardrails on upgrade,

    with no manual step, as long as their text still matches a role YAML seed.
    A legacy hold that does NOT match any current seed keeps blocking (the pre-#1726 default).
    """
    path = tmp_path / "staff_holds.json"
    path.write_text(
        json.dumps(
            {
                "holds": [
                    {
                        "id": "hold-a",
                        "text": "Never merge",  # merged seed applies_to is ["night-watch", "steward"]
                        "set_on": "2026-09-22",
                        "lifted_when": "",
                        "applies_to": ["steward", "night-watch"],  # order differs from the seed; text still matches
                        "active": True,
                    },
                    {
                        "id": "hold-b",
                        "text": "freeze Maxwell starts",  # not seeded by any role
                        "set_on": "2026-09-22",
                        "lifted_when": "",
                        "applies_to": ["*"],
                        "active": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    holds = holds_mod.HoldsList(path, roles_loader=_roles)
    loaded = {h.text: h.kind for h in holds.load()}
    assert loaded == {"Never merge": "guardrail", "freeze Maxwell starts": "schedule"}
    # the migration is persisted, so a second load (even with roles unavailable) is stable
    stale_roles_holds = holds_mod.HoldsList(path, roles_loader=dict)
    assert {h.text: h.kind for h in stale_roles_holds.load()} == loaded
    # "freeze Maxwell starts" (schedule, applies_to "*") blocks every role...
    assert holds.blocking("steward").text == "freeze Maxwell starts"  # type: ignore[union-attr]
    # ...but with only the guardrail active, the same role is not blocked
    holds.replace([{"text": "Never merge", "applies_to": ["steward", "night-watch"], "kind": "guardrail"}])
    assert holds.blocking("steward") is None


@pytest.mark.unit
def test_legacy_seeded_hold_still_migrates_after_a_role_drops_it(tmp_path: Path) -> None:
    """The live hub case: holds seeded for barb + orchestrator, then orchestrator was retired
    and its YAML no longer lists them. Matching is by seeded text, so they still become guardrails.
    """
    path = tmp_path / "staff_holds.json"
    path.write_text(
        json.dumps(
            {
                "holds": [
                    {
                        "id": "hold-a",
                        "text": "never MERGE ",  # case/whitespace differ from the seed
                        "set_on": "2026-09-22",
                        "applies_to": ["steward", "night-watch", "retired-role"],
                        "active": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    holds = holds_mod.HoldsList(path, roles_loader=_roles)
    [hold] = holds.load()
    assert hold.kind == "guardrail"
    assert hold.applies_to == ["steward", "night-watch", "retired-role"]
    assert holds.blocking("retired-role") is None


@pytest.mark.unit
def test_guardrail_hold_still_reaches_the_briefing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Guardrail text flows into the pre-work briefing an agent reads before starting (#1229, #1726)."""
    from coordination import briefing as briefing_mod

    holds = holds_mod.HoldsList(tmp_path / "staff_holds.json", roles_loader=_roles)
    holds.load()  # seed: "no bulk stale-queue cancel" / "never merge" are guardrails

    class _S:
        def __init__(self) -> None:
            self.holds = holds

    monkeypatch.setattr(briefing_mod, "get_scheduler", lambda: _S())
    rows, warnings = briefing_mod._holds()
    assert warnings == []
    assert {r["text"] for r in rows} == {"no bulk stale-queue cancel", "never merge"}
    assert all(r["kind"] == "guardrail" for r in rows)


@pytest.mark.unit
def test_scheduler_evaluate_and_status_ignore_guardrail_holds(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]],
) -> None:
    """Roster/schedule status: a role with only guardrail holds stays dispatchable (#1726)."""
    s, runner, clock = sched
    role = runner.roles()["night-watch"]
    s.holds.replace([{"text": "guardrail note", "applies_to": ["night-watch"], "kind": "guardrail"}])
    report = s.evaluate(role, clock["now"])
    assert report["hold"] is None
    rows = {r["role"]: r for r in s.status()}
    assert rows["night-watch"]["hold"] is None
    # a schedule-kind hold on the same role still blocks
    s.holds.replace(
        [
            {"text": "guardrail note", "applies_to": ["night-watch"], "kind": "guardrail"},
            {"text": "real freeze", "applies_to": ["night-watch"], "kind": "schedule"},
        ]
    )
    assert s.evaluate(role, clock["now"])["hold"] == "real freeze"


# ── budget ───────────────────────────────────────────────────────────────
class _FakeStore:
    def __init__(self, spend: dict[str, float]) -> None:
        self.spend = spend
        self.queries: list[str] = []

    def spend_by_role_since(self, since_iso: str) -> dict[str, float]:
        self.queries.append(since_iso)
        return dict(self.spend)


@pytest.mark.unit
def test_budget_can_run_thresholds_and_debounce() -> None:
    role = _roles()["night-watch"]  # $15/day, $3/run
    store = _FakeStore({"night-watch": 0.0})
    alerts: list[tuple[str, str, float]] = []
    now = _la(2026, 9, 22, 10)
    guard = budget_mod.BudgetGuard(store, alert_sink=lambda r, m, f: alerts.append((r, m, f)), clock=lambda: now)  # type: ignore[arg-type]
    assert guard.can_run(role) == (True, "$0.00 of $15.00 spent today")
    assert store.queries[-1] == "2026-09-22T07:00:00Z"  # local midnight in UTC
    store.spend["night-watch"] = 11.5  # 76 %
    ok, _ = guard.can_run(role)
    assert ok and [a[1] for a in alerts] == ["75% of daily budget: $11.50 of $15.00"]
    guard.can_run(role)
    assert len(alerts) == 1  # debounced
    store.spend["night-watch"] = 13.0  # 86 %: fits under cap alone, but a $3 run would not
    ok, reason = guard.can_run(role)
    assert not ok and "would exceed" in reason and len(alerts) == 1
    store.spend["night-watch"] = 15.0
    ok, reason = guard.can_run(role)
    assert not ok and "reached" in reason
    assert [a[2] >= 1.0 for a in alerts[1:]] == [True, True]  # 90 % and 100 % fire together at 100 %
    now = now + timedelta(hours=6, minutes=1)
    guard.can_run(role)
    assert len(alerts) == 6  # every threshold re-alerts after the debounce window
    assert guard.can_run(_roles()["ad-hoc"]) == (True, "no daily budget")


# ── scheduler ────────────────────────────────────────────────────────────
class _FakeRunner:
    """Records submissions and writes a queued row so ``active_runs`` sees it."""

    machine = "TestNode"

    def __init__(self, store: store_mod.RunStore, roles: dict[str, roles_mod.RoleSpec]) -> None:
        self.store = store
        self._roles = roles
        self.submitted: list[RunRequest] = []
        self.reject = False

    def roles(self) -> dict[str, roles_mod.RoleSpec]:
        return self._roles

    def submit(self, req: RunRequest) -> store_mod.RunRecord:
        if self.reject:
            raise ValueError("runner said no")
        self.submitted.append(req)
        rec = store_mod.RunRecord(
            id=f"run-{len(self.submitted)}",
            role=req.role,
            provider="fake",
            model=None,
            machine=self.machine,
            repo=req.repo,
            target_kind="prompt",
            target_ref="",
            prompt=req.prompt,
            requested_by=req.requested_by,
        )
        return self.store.create_run(rec)


@pytest.fixture
def sched(tmp_path: Path) -> tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]]:
    store = store_mod.RunStore(tmp_path / "runs.sqlite3")
    runner = _FakeRunner(store, _roles())
    clock = {"now": _la(2026, 9, 22, 21, 0)}
    holds = holds_mod.HoldsList(tmp_path / "holds.json", roles_loader=dict)
    holds.replace([])
    guard = budget_mod.BudgetGuard(store, alert_sink=lambda *_: None, clock=lambda: clock["now"])
    s = scheduler_mod.StaffScheduler(
        runner,
        holds,
        guard,
        tick_seconds=30,
        clock=lambda: clock["now"],
        state_file=tmp_path / "state.json",  # type: ignore[arg-type]
    )
    return s, runner, clock


@pytest.mark.unit
def test_scheduler_fires_once_per_slot_and_persists_state(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]],
) -> None:
    s, runner, clock = sched
    assert s.tick() == [] and runner.submitted == []  # 21:00 — slot not due; cursor anchored
    clock["now"] = _la(2026, 9, 22, 22, 0, 10)
    slot = _la(2026, 9, 22, 22, 0).isoformat()
    assert s.tick() == [{"role": "night-watch", "slot": slot, "fired": True, "run_id": "run-1"}]
    req = runner.submitted[0]
    assert (req.role, req.repo) == ("night-watch", "UpstreamDrift")
    assert req.prompt.startswith("Scheduled ") and "pass on UpstreamDrift." in req.prompt
    assert req.requested_by == "scheduler"
    clock["now"] = _la(2026, 9, 22, 22, 0, 40)
    assert s.tick() == [] and len(runner.submitted) == 1  # same slot, not refired
    state = json.loads(s.path.read_text(encoding="utf-8"))
    assert state["night-watch"]["last_fired"] == _la(2026, 9, 22, 22, 0, 10).isoformat()
    assert "run-1" in state["night-watch"]["last_reason"]
    # a fresh scheduler on the same state file does not refire the handled slot
    s2 = scheduler_mod.StaffScheduler(runner, s.holds, s.budget, clock=lambda: clock["now"], state_file=s.path)  # type: ignore[arg-type]
    assert s2.tick() == []
    # asleep through one slot → exactly one run when it wakes
    runner.store.update_run("run-1", status="succeeded")
    clock["now"] = _la(2026, 9, 23, 23, 0)
    assert [d["fired"] for d in s2.tick()] == [True] and len(runner.submitted) == 2
    assert s2.tick() == []


@pytest.mark.unit
def test_scheduler_issue_remediator_picks_next_repo_with_eligible_issue(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s, runner, clock = sched
    runner._roles = {"issue-remediator": _issue_remediator_role(["AffineDrift", "Runner_Dashboard"])}

    def _fetch(repo: str) -> tuple[list[dict[str, object]], str | None]:
        if repo == "AffineDrift":
            return ([{"number": 11, "labels": [{"name": "do-not-automate"}]}], None)
        if repo == "Runner_Dashboard":
            return ([{"number": 42, "labels": [{"name": "high"}]}], None)
        return ([], None)

    monkeypatch.setattr(scheduler_mod, "fetch_open_issues", _fetch)
    monkeypatch.setattr(
        scheduler_mod,
        "fetch_issue_claim_status",
        lambda repo, issue: {"available": True, "held": False, "reason": "", "agent": "", "session": ""},
    )
    monkeypatch.setattr(scheduler_mod.claim_guard, "scheduler_blocker", lambda *args, **kwargs: "")

    s.tick()  # anchor cursor before due slot
    clock["now"] = _la(2026, 9, 22, 22, 0, 10)
    decisions = s.tick()
    assert decisions == [
        {"role": "issue-remediator", "slot": _la(2026, 9, 22, 22, 0).isoformat(), "fired": True, "run_id": "run-1"}
    ]
    assert len(runner.submitted) == 1
    req = runner.submitted[0]
    assert req.repo == "Runner_Dashboard"
    assert req.issue == 42


@pytest.mark.unit
def test_scheduler_issue_remediator_records_skip_when_no_repo_has_eligible_issue(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s, runner, clock = sched
    runner._roles = {"issue-remediator": _issue_remediator_role(["AffineDrift", "Runner_Dashboard"])}

    monkeypatch.setattr(
        scheduler_mod,
        "fetch_open_issues",
        lambda repo: ([{"number": 7, "labels": [{"name": "do-not-automate"}]}], None),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "fetch_issue_claim_status",
        lambda repo, issue: {"available": True, "held": True, "reason": "open branch", "agent": "", "session": ""},
    )
    monkeypatch.setattr(scheduler_mod.claim_guard, "scheduler_blocker", lambda *args, **kwargs: "")

    s.tick()  # anchor cursor before due slot
    clock["now"] = _la(2026, 9, 22, 22, 0, 10)
    [decision] = s.tick()
    assert decision["fired"] is False
    assert decision["reason"].startswith("no eligible issues")
    assert runner.submitted == []
    assert "no eligible issues" in s._load_state()["issue-remediator"]["last_reason"]  # noqa: SLF001


@pytest.mark.unit
def test_scheduler_stale_cursor_reseeds_to_now_and_fires_at_most_once(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]],
) -> None:
    s, runner, clock = sched
    clock["now"] = _la(2026, 10, 23, 12, 0)
    s.path.write_text(json.dumps({"night-watch": {"cursor": _la(2026, 9, 23, 22, 0).isoformat()}}), encoding="utf-8")
    report = s.status()[0]
    assert report["role"] == "night-watch"
    assert datetime.fromisoformat(report["next_fire"]) > clock["now"]
    assert s.tick() == [] and runner.submitted == []  # a 30-day-old slot is not replayed
    clock["now"] = _la(2026, 10, 23, 22, 0, 5)
    assert [d["fired"] for d in s.tick()] == [True] and len(runner.submitted) == 1
    assert s.tick() == []


@pytest.mark.unit
def test_scheduler_gates_window_hold_active_run_budget_and_runner_errors(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]],
) -> None:
    s, runner, clock = sched
    role = runner.roles()["night-watch"]
    # window: 22:00 slot handled at 07:00 the next morning is outside 22–06
    s.tick()
    clock["now"] = _la(2026, 9, 23, 7, 0)
    assert s.tick()[0]["reason"] == "outside run window"
    # hold
    s.holds.replace([{"text": "no overnight runs", "applies_to": ["night-watch"]}])
    clock["now"] = _la(2026, 9, 23, 22, 0, 5)
    assert s.tick()[0]["reason"] == "hold: no overnight runs"
    assert s.evaluate(role, clock["now"])["hold"] == "no overnight runs"
    s.holds.replace([{"text": "unrelated", "applies_to": ["steward"]}])
    # active run for the role
    runner.submit(RunRequest(role="night-watch", prompt="manual"))
    clock["now"] = _la(2026, 9, 24, 22, 0, 5)
    assert s.tick()[0]["reason"] == "run run-1 still active"
    runner.store.update_run("run-1", status="succeeded", cost_usd=15.0)
    # budget: $15 spent today (created_at is "now" in UTC, i.e. today) → refused
    clock["now"] = _la(2026, 9, 25, 22, 0, 5)
    runner.store.update_run("run-1", created_at=budget_mod.day_start_iso(clock["now"]))
    assert s.tick()[0]["reason"].startswith("budget: daily budget $15.00 reached")
    runner.store.update_run("run-1", cost_usd=0.0)
    # runner rejects → skipped, slot consumed, no crash
    runner.reject = True
    clock["now"] = _la(2026, 9, 26, 22, 0, 5)
    assert s.tick()[0]["reason"] == "runner said no"
    runner.reject = False
    assert s.tick() == []
    assert len(runner.submitted) == 1  # only the manual run ever got through


@pytest.mark.unit
def test_scheduler_status_reports_every_dispatchable_role_and_bad_cron(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]],
) -> None:
    s, runner, clock = sched
    runner._roles["broken"] = roles_mod.parse_role({"name": "broken", "providers": ["fake"], "schedule": "bad"})
    rows = {r["role"]: r for r in s.status()}
    assert [r["role"] for r in s.status()][:2] == ["broken", "night-watch"]  # scheduled roles first
    nw = rows["night-watch"]
    assert nw["next_fire"] == _la(2026, 9, 22, 22, 0).isoformat() and nw["in_window"] is False
    assert nw["budget_ok"] and nw["hold"] is None and nw["last_fired"] is None
    assert rows["ad-hoc"]["next_fire"] is None and "schedule_error" in rows["broken"]
    assert s.tick() == []  # a bad schedule never raises out of the tick


@pytest.mark.unit
def test_scheduler_thread_start_stop_and_tolerates_tick_errors(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]], monkeypatch: pytest.MonkeyPatch
) -> None:
    s, _, _ = sched
    s.tick_seconds = 0.01
    monkeypatch.setattr(s, "tick", lambda now=None: 1 / 0)
    s.start()
    s.start()  # idempotent
    assert s.running
    s.stop()
    assert s._thread is not None
    s._thread.join(timeout=2)
    assert not s.running


# ── routes ───────────────────────────────────────────────────────────────
@pytest.fixture
def client(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]], monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    from identity import Principal, require_fleet_peer, require_orchestrator_peer, require_scope  # noqa: PLC0415
    from routers import staff_schedule as schedule_router  # noqa: PLC0415

    admin = Principal(id="test-admin", type="bot", name="Test Admin", roles=["admin"])
    monkeypatch.setattr(scheduler_mod, "_scheduler", sched[0])
    app = FastAPI()
    app.include_router(schedule_router.router)
    app.dependency_overrides[require_fleet_peer] = lambda: "test-peer"
    app.dependency_overrides[require_orchestrator_peer] = lambda: "test-orchestrator"
    app.dependency_overrides[require_scope("staff.admin")] = lambda: admin
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    scheduler_mod.reset_scheduler()


@pytest.mark.unit
def test_holds_routes_get_put_validate(client: TestClient) -> None:
    assert client.get("/api/staff/holds").json()["holds"] == []
    body = {"holds": [{"text": "no bulk stale-queue cancel", "applies_to": ["night-watch"]}]}
    r = client.put("/api/staff/holds", json=body, headers=_XHR)
    assert r.status_code == 200, r.text
    saved = r.json()["holds"]
    assert saved[0]["text"] == "no bulk stale-queue cancel" and saved[0]["active"] is True
    assert saved[0]["kind"] == "schedule"  # created via the API, not seeded (#1726)
    assert client.get("/api/staff/holds").json()["holds"] == saved
    assert client.put("/api/staff/holds", json={"holds": [{"text": ""}]}, headers=_XHR).status_code == 422
    dup = {"holds": [{"id": "d", "text": "a"}, {"id": "d", "text": "b"}]}
    assert client.put("/api/staff/holds", json=dup, headers=_XHR).status_code == 422


@pytest.mark.unit
def test_schedule_route_reports_roles(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAFF_SCHEDULER_ENABLED", "0")
    data = client.get("/api/staff/schedule").json()
    assert data["machine"] == "TestNode" and data["enabled"] is False and data["running"] is False
    roles = {r["role"]: r for r in data["roles"]}
    assert roles["night-watch"]["schedule"] == "0 22 * * *"
    assert roles["night-watch"]["enabled"] is False
    assert roles["night-watch"]["next_fire"] is None
    assert "inactive on this node" in roles["night-watch"]["hold"]
    assert roles["ad-hoc"]["next_fire"] is None and roles["ad-hoc"]["enabled"] is False


@pytest.mark.unit
def test_start_scheduler_respects_env_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from routers import staff_schedule as schedule_router  # noqa: PLC0415
    from staff import reconcile as reconcile_mod  # noqa: PLC0415

    started: list[bool] = []
    reconcile_kwargs: list[dict[str, Any]] = []

    class _S:
        def start(self) -> None:
            started.append(True)

        def stop(self, join_timeout: float = 0.0) -> None:  # graceful-shutdown hook (#4750)
            pass

    def _record_reconcile(*_a: Any, **k: Any) -> list[str]:
        reconcile_kwargs.append(k)
        return []

    monkeypatch.setattr(reconcile_mod, "reconcile_orphaned_runs", _record_reconcile)
    monkeypatch.setattr(schedule_router, "get_scheduler", lambda: _S())
    monkeypatch.setenv("STAFF_SCHEDULER_ENABLED", "false")
    schedule_router.start_scheduler()
    if schedule_router._bootstrap_thread is not None:
        schedule_router._bootstrap_thread.join(timeout=2)
    assert started == []
    monkeypatch.setenv("STAFF_SCHEDULER_ENABLED", "1")
    schedule_router.start_scheduler()
    if schedule_router._bootstrap_thread is not None:
        schedule_router._bootstrap_thread.join(timeout=2)
    assert started == [True]
    assert reconcile_kwargs and reconcile_kwargs[0].get("requeue_queued") is True


@pytest.mark.unit
def test_leader_lease_prefers_primary_and_expires_to_failover(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]], monkeypatch: pytest.MonkeyPatch
) -> None:
    s, _, clock = sched
    monkeypatch.setenv("STAFF_SCHEDULER_LEADER_CHAIN", "hub-a,node-b")
    t0 = _la(2026, 9, 22, 22, 0, 0)
    desk = s.acquire_leader_lease("hub-a", now=t0, ttl_seconds=30)
    assert desk["granted"] is True and desk["holder"] == "hub-a"
    blocked = s.acquire_leader_lease("node-b", now=t0 + timedelta(seconds=1), ttl_seconds=30)
    assert blocked["granted"] is False and blocked["holder"] == "hub-a"
    takeover = s.acquire_leader_lease("node-b", now=t0 + timedelta(seconds=31), ttl_seconds=30)
    assert takeover["granted"] is True and takeover["holder"] == "node-b"
    preempt = s.acquire_leader_lease("hub-a", now=t0 + timedelta(seconds=32), ttl_seconds=30)
    assert preempt["granted"] is True and preempt["holder"] == "hub-a"


@pytest.mark.unit
def test_leader_lease_denies_portable_machine_even_in_chain(
    sched: tuple[scheduler_mod.StaffScheduler, _FakeRunner, dict[str, datetime]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A node flagged ``portable`` (#3323) never wins the leader lease, even if an
    operator's env var mistakenly lists it in the chain, so no scheduled or
    required role ever fires there."""
    from staff import scheduler_leader_lease as lease_mod  # noqa: PLC0415

    s, _, _ = sched
    monkeypatch.setattr(lease_mod, "is_portable_machine", lambda machine: machine == "node-c")
    monkeypatch.setenv("STAFF_SCHEDULER_LEADER_CHAIN", "node-c,hub-a")
    t0 = _la(2026, 9, 22, 22, 0, 0)
    denied = s.acquire_leader_lease("node-c", now=t0, ttl_seconds=30)
    assert denied["granted"] is False and denied["holder"] == ""
    granted = s.acquire_leader_lease("hub-a", now=t0, ttl_seconds=30)
    assert granted["granted"] is True and granted["holder"] == "hub-a"


@pytest.mark.unit
def test_scheduler_tick_never_fires_on_portable_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No role is scheduled or required on a portable node, even with lease fencing
    disabled entirely (no ``STAFF_SCHEDULER_LEADER_CHAIN``)."""
    from staff import scheduler_leader_lease as lease_mod  # noqa: PLC0415

    monkeypatch.setattr(lease_mod, "is_portable_machine", lambda machine: machine == "node-c")
    store = store_mod.RunStore(tmp_path / "runs.sqlite3")
    roles = {
        "maintenance": roles_mod.parse_role(
            {
                "name": "maintenance",
                "providers": ["fake"],
                "schedule": "* * * * *",
                "repos": ["UpstreamDrift"],
                "budget": {"usd_per_run": 3, "usd_per_day": 15},
            }
        )
    }
    runner = _FakeRunner(store, roles)
    runner.machine = "node-c"
    clock = {"now": _la(2026, 9, 22, 22, 0, 0)}
    holds = holds_mod.HoldsList(tmp_path / "holds.json", roles_loader=dict)
    holds.replace([])
    guard = budget_mod.BudgetGuard(store, alert_sink=lambda *_: None, clock=lambda: clock["now"])
    state_file = tmp_path / "shared-state.json"
    s = scheduler_mod.StaffScheduler(runner, holds, guard, clock=lambda: clock["now"], state_file=state_file)  # type: ignore[arg-type]
    assert s.tick() == []
    clock["now"] = _la(2026, 9, 22, 22, 1, 0)
    assert s.tick() == []
    assert runner.submitted == []


@pytest.mark.unit
def test_scheduler_tick_skips_when_non_leader_lease_active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = store_mod.RunStore(tmp_path / "runs.sqlite3")
    roles = {
        "night-watch": roles_mod.parse_role(
            {
                "name": "night-watch",
                "providers": ["fake"],
                "schedule": "* * * * *",
                "repos": ["UpstreamDrift"],
                "budget": {"usd_per_run": 3, "usd_per_day": 15},
            }
        )
    }
    runner = _FakeRunner(store, roles)
    runner.machine = "node-b"
    clock = {"now": _la(2026, 9, 22, 21, 59, 50)}
    holds = holds_mod.HoldsList(tmp_path / "holds.json", roles_loader=dict)
    holds.replace([])
    guard = budget_mod.BudgetGuard(store, alert_sink=lambda *_: None, clock=lambda: clock["now"])
    state_file = tmp_path / "shared-state.json"
    s = scheduler_mod.StaffScheduler(runner, holds, guard, clock=lambda: clock["now"], state_file=state_file)  # type: ignore[arg-type]
    assert s.tick() == []  # anchor cursor before the due slot while lease logic is disabled
    monkeypatch.setenv("STAFF_SCHEDULER_LEADER_CHAIN", "hub-a,node-b")
    s.acquire_leader_lease("hub-a", now=_la(2026, 9, 22, 22, 0, 0), ttl_seconds=20)
    clock["now"] = _la(2026, 9, 22, 22, 0, 5)
    assert s.tick() == []
    assert runner.submitted == []
    clock["now"] = _la(2026, 9, 22, 22, 0, 25)
    assert [d["fired"] for d in s.tick()] == [True]


@pytest.mark.unit
def test_scheduler_tick_skips_when_schedule_home_is_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    placements_file = tmp_path / "placements.json"
    placements_file.write_text(json.dumps({"night-watch": "hub-a"}), encoding="utf-8")
    monkeypatch.setenv("STAFF_SCHEDULE_PLACEMENTS_FILE", str(placements_file))
    store = store_mod.RunStore(tmp_path / "runs.sqlite3")
    roles = {
        "night-watch": roles_mod.parse_role(
            {
                "name": "night-watch",
                "providers": ["fake"],
                "schedule": "* * * * *",
                "repos": ["UpstreamDrift"],
                "budget": {"usd_per_run": 3, "usd_per_day": 15},
            }
        )
    }
    runner = _FakeRunner(store, roles)
    runner.machine = "node-b"
    clock = {"now": _la(2026, 9, 22, 21, 59, 50)}
    holds = holds_mod.HoldsList(tmp_path / "holds.json", roles_loader=dict)
    holds.replace([])
    guard = budget_mod.BudgetGuard(store, alert_sink=lambda *_: None, clock=lambda: clock["now"])
    s = scheduler_mod.StaffScheduler(
        runner,
        holds,
        guard,
        clock=lambda: clock["now"],
        state_file=tmp_path / "state.json",  # type: ignore[arg-type]
    )
    assert s.tick() == []
    clock["now"] = _la(2026, 9, 22, 22, 0, 5)
    decision = s.tick()[0]
    assert decision["fired"] is False and "hub-a" in decision["reason"]
    assert runner.submitted == []


@pytest.mark.unit
def test_schedule_route_includes_inventory_host_and_placement_guard(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    placements_file = tmp_path / "placements.json"
    monkeypatch.setenv("STAFF_SCHEDULE_PLACEMENTS_FILE", str(placements_file))
    body = client.get("/api/staff/schedule").json()
    assert body["inventory"]
    nw = next(row for row in body["roles"] if row["role"] == "night-watch")
    assert nw["host"]
    reg = {
        "version": 1,
        "machines": [{"name": "hub-a", "staff": {"roles_enabled": ["maintenance"]}}],
    }
    monkeypatch.setattr("machine_registry.load_machine_registry", lambda: reg)
    denied = client.put(
        "/api/staff/schedule/placements/night-watch",
        json={"host": "hub-a"},
        headers=_XHR,
    )
    assert denied.status_code == 422


@pytest.mark.unit
def test_migrate_off_host_rejects_blank_targets(client: TestClient) -> None:
    resp = client.post(
        "/api/staff/schedule/migrate-off-host",
        json={"source_host": "node-c", "targets": ["  "]},
        headers=_XHR,
    )
    assert resp.status_code == 422


@pytest.mark.unit
def test_migrate_off_host_dry_run_keeps_scheduler_running(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    placements_file = tmp_path / "placements.json"
    placements_file.write_text(json.dumps({"night-watch": "node-c"}), encoding="utf-8")
    monkeypatch.setenv("STAFF_SCHEDULE_PLACEMENTS_FILE", str(placements_file))
    reg = {
        "version": 1,
        "machines": [
            {"name": "node-c", "portable": True},
            {"name": "hub-a", "staff": {"roles_enabled": ["*"]}},
        ],
    }
    monkeypatch.setattr("machine_registry.load_machine_registry", lambda: reg)
    sched = scheduler_mod.get_scheduler()
    sched.start()
    assert sched.running
    resp = client.post(
        "/api/staff/schedule/migrate-off-host",
        json={"source_host": "node-c", "targets": ["hub-a"], "dry_run": True},
        headers=_XHR,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["dry_run"] is True
    assert sched.running


def test_scheduled_repo_rotates_one_repo_per_day() -> None:
    repos = ("A", "B", "C")
    days = [_la(2026, 9, d, 22, 0) for d in (22, 23, 24, 25)]
    picked = [scheduler_mod.scheduled_repo(repos, d) for d in days]
    assert sorted(picked[:3]) == ["A", "B", "C"] and picked[3] == picked[0]
    assert scheduler_mod.scheduled_repo((), days[0]) == ""


def test_active_holds_feeds_summary_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``GET /api/staff/summary`` reads ``holds.active_holds`` (it was missing, so summary showed none)."""
    path = tmp_path / "holds.json"
    path.write_text(
        json.dumps({"holds": [{"text": "keep", "applies_to": ["barb"]}, {"text": "old", "active": False}]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("STAFF_HOLDS_FILE", str(path))
    assert [h["text"] for h in holds_mod.active_holds()] == ["keep"]
