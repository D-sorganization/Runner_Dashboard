"""``/api/usage`` provider rows: observed usage, and limits only when known (#5221)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from staff.store import RunRecord, RunStore

from staff import quota, usage_snapshot

NOW = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)
RESET = NOW + timedelta(hours=3)
SEVEN = ["claude", "codex", "antigravity", "cursor-agent", "grok", "qwen", "muse"]


def _rows(**overrides: Any) -> dict[str, dict[str, Any]]:
    from staff import provider_usage

    args: dict[str, Any] = {"ledger": [], "plans": {}, "fleet": {"providers": []}, "now": NOW, **overrides}
    return {row["provider"]: row for row in provider_usage.rows(**args)}


def _fleet(provider: str, *, stale: bool = False, reset_at: datetime | None = RESET) -> dict[str, Any]:
    row = {"provider": provider, "quota_used_pct": 40.0, "reset_at": reset_at.isoformat() if reset_at else None}
    return {"snapshot_stale": stale, "providers": [row]}


@pytest.mark.unit
def test_muse_is_billed_as_a_subscription() -> None:
    assert {quota.billing(p) for p in ("muse", "muse_cli", "muse-cli")} == {"subscription"}


@pytest.mark.unit
def test_seven_providers_report_unknown_limits_without_inventing_them() -> None:
    rows = _rows()
    assert list(rows) == SEVEN
    for row in rows.values():
        assert row["billing"] == "subscription"
        assert row["observed"] == {"runs": 0, "input_tokens": 0, "output_tokens": 0, "wall_seconds": 0.0}
        assert row["used_percent"] is None and row["resets_at"] is None and row["limit_source"] is None
        assert row["limit_label"] == "Unknown" and row["reset_label"] == "Unknown"


@pytest.mark.unit
def test_observed_usage_folds_provider_aliases_and_ignores_other_providers() -> None:
    used = {"runs": 2, "input_tokens": 10, "output_tokens": 5, "wall_seconds": 1.5}
    rows = _rows(ledger=[{"key": key, **used} for key in ("antigravity", "gemini", "ollama", "retired-cli")])
    assert rows["antigravity"]["observed"] == {
        "runs": 4,
        "input_tokens": 20,
        "output_tokens": 10,
        "wall_seconds": 3.0,
    }
    assert sum(row["observed"]["runs"] for row in rows.values()) == 4


@pytest.mark.unit
def test_unreadable_ledger_is_unknown_not_zero() -> None:
    assert all(row["observed"] is None for row in _rows(ledger=None).values())


@pytest.mark.unit
def test_known_plan_window_supplies_limit_and_reset() -> None:
    snap = quota.QuotaSnapshot("claude", NOW, "claude-stream", (quota.QuotaWindow("five_hour", 23.0, RESET),))
    row = _rows(plans={"claude": snap}, fleet=_fleet("claude"))["claude"]
    assert row["used_percent"] == 23.0 and row["limit_source"] == "claude-stream"
    assert row["limit_label"] == "100% of five_hour window"
    assert row["resets_at"] == row["reset_label"] == "2026-12-21T21:00:00Z"


@pytest.mark.unit
def test_plan_window_without_reset_labels_only_the_reset_unknown() -> None:
    snap = quota.QuotaSnapshot("codex", NOW, "codex-session-log", (quota.QuotaWindow("seven_day", 9.0),))
    row = _rows(plans={"codex": snap})["codex"]
    assert row["limit_label"] == "100% of seven_day window"
    assert row["resets_at"] is None and row["reset_label"] == "Unknown"


@pytest.mark.unit
def test_usage_tracker_fills_providers_without_a_local_reader() -> None:
    row = _rows(fleet=_fleet("grok_cli"))["grok"]
    assert row["used_percent"] == 40.0 and row["limit_source"] == "usage-tracker"
    assert row["resets_at"] == "2026-12-21T21:00:00Z"


@pytest.mark.unit
def test_known_reset_survives_an_unknown_used_percent() -> None:
    fleet = {
        "snapshot_stale": False,
        "providers": [{"provider": "grok", "quota_used_pct": None, "reset_at": RESET.isoformat()}],
    }
    row = _rows(fleet=fleet)["grok"]
    assert row["used_percent"] is None and row["limit_label"] == "Unknown"
    assert row["resets_at"] == row["reset_label"] == "2026-12-21T21:00:00Z"
    assert row["limit_source"] == "usage-tracker"


@pytest.mark.unit
@pytest.mark.parametrize("reset_only_first", [True, False], ids=["reset-only-first", "known-limit-first"])
def test_known_limit_outranks_a_reset_only_reading_of_the_same_row(reset_only_first: bool) -> None:
    reset_only = {"provider": "gemini", "quota_used_pct": None, "reset_at": RESET.isoformat()}
    known = {"provider": "antigravity", "quota_used_pct": 12.0, "reset_at": None}
    providers = [reset_only, known] if reset_only_first else [known, reset_only]
    row = _rows(fleet={"snapshot_stale": False, "providers": providers})["antigravity"]
    assert row["used_percent"] == 12.0 and row["limit_label"] == "100% of plan quota"
    assert row["resets_at"] == row["reset_label"] == "2026-12-21T21:00:00Z"


@pytest.mark.unit
@pytest.mark.parametrize(
    "fleet",
    [_fleet("grok", stale=True), _fleet("grok", reset_at=NOW - timedelta(minutes=1)), _fleet("not-a-provider")],
    ids=["stale", "window-already-reset", "unregistered"],
)
def test_outdated_usage_tracker_reading_stays_unknown(fleet: dict[str, Any]) -> None:
    assert _rows(fleet=fleet)["grok"]["limit_label"] == "Unknown"


@pytest.mark.unit
def test_usage_route_returns_a_row_for_every_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import usage_monitoring
    from routers import repos, repos_stats

    from staff import runner_registry

    store = RunStore(tmp_path / "runs.sqlite3")
    store.create_run(
        RunRecord(
            id="r1",
            role="ad-hoc",
            provider="qwen",
            model=None,
            machine="node-a",
            repo="",
            target_kind="prompt",
            target_ref="",
            prompt="x",
            input_tokens=7,
        )
    )
    monkeypatch.setattr(
        runner_registry, "_runner", SimpleNamespace(store=store, machine="node-a", join_all=lambda: None)
    )
    monkeypatch.setattr(usage_snapshot, "_STORE", usage_snapshot.UsageSnapshotStore(tmp_path / "snapshot.json"))
    monkeypatch.setattr(repos, "_cache_get", lambda _key, _ttl: None)
    monkeypatch.setattr(repos, "_cache_set", lambda _key, _value: None)
    monkeypatch.setattr(repos, "_usage_monitoring", usage_monitoring)
    monkeypatch.setattr(repos_stats, "should_proxy_fleet_to_hub", lambda _request: False)

    body = asyncio.run(repos_stats.get_usage_monitoring(SimpleNamespace()))  # type: ignore[arg-type]
    rows = {row["provider"]: row for row in body["providers"]}
    store.close()
    assert list(rows) == SEVEN
    assert rows["qwen"]["observed"]["runs"] == 1 and rows["qwen"]["observed"]["input_tokens"] == 7
    assert rows["muse"]["limit_label"] == "Unknown"
    assert body["observed_scope"]["machine"] == "node-a" and body["observed_scope"]["since"]
    assert "usage_sources" in body and "summary" in body


@pytest.mark.unit
@pytest.mark.parametrize("fuller_first", [True, False], ids=["fuller-first", "fuller-last"])
def test_reset_follows_the_fuller_reading_of_a_shared_row_in_either_order(fuller_first: bool) -> None:
    older = {"provider": "gemini", "quota_used_pct": 12.0, "reset_at": RESET.isoformat()}
    newer = {"provider": "antigravity", "quota_used_pct": 80.0, "reset_at": (RESET + timedelta(days=1)).isoformat()}
    providers = [newer, older] if fuller_first else [older, newer]
    row = _rows(fleet={"snapshot_stale": False, "providers": providers})["antigravity"]
    assert row["used_percent"] == 80.0
    assert row["resets_at"] == row["reset_label"] == "2026-12-22T21:00:00Z"
