"""BudgetGuard routes prepaid providers through the fixed-budget allowlist (issue #4991).

Subscription providers keep the plan-window check; prepaid providers are gated by
their allowlist's fixed daily USD budget plus the optional per-run reservation.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from staff.budget import BudgetGuard
from staff.role_spec import RoleSpec
from staff.store import RunRecord, RunStore

from staff import prepaid_allowlist

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
_TODAY = "2026-12-07T09:00:00Z"


def _role(*providers: str, usd_per_day: float = 0.0, usd_per_run: float = 0.0) -> RoleSpec:
    return RoleSpec(
        name="planner",
        title="Planner",
        providers=providers,
        budget_usd_per_day=usd_per_day,
        budget_usd_per_run=usd_per_run,
    )


def _guard(store: RunStore, *, quota_check=None, allowlist_path: Path | None = None) -> BudgetGuard:
    def _prepaid(provider: str, spent: float) -> tuple[bool, str]:
        return prepaid_allowlist.check(provider, spent, path=allowlist_path)

    return BudgetGuard(
        store,
        clock=lambda: _NOW,
        tz="UTC",
        quota_check=quota_check,
        prepaid_check=_prepaid,
    )


def _allowlist(tmp_path: Path, budget: float = 5.0, per_run: float = 0.0) -> Path:
    path = tmp_path / "allowlist.json"
    path.write_text(
        '{"schema_version": "staff-prepaid-allowlist.v1", "providers": '
        f'{{"subq": {{"usd_per_day": {budget}, "usd_per_run": {per_run}}}}}}}',
        encoding="utf-8",
    )
    return path


def _spend(store: RunStore, cost_usd: float, *, provider: str = "subq", created_at: str = _TODAY) -> None:
    store.create_run(
        RunRecord(
            id=f"run-{provider}-{cost_usd}-{created_at}",
            role="planner",
            provider=provider,
            model="subq-snap-1.3",
            machine="m",
            repo="repo",
            target_kind="prompt",
            target_ref="",
            prompt="",
            status="succeeded",
            created_at=created_at,
            cost_usd=cost_usd,
        )
    )


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    prepaid_allowlist.clear_allowlist_cache()
    yield
    prepaid_allowlist.clear_allowlist_cache()


def test_prepaid_under_budget_passes_without_plan_window_check(tmp_path: Path) -> None:
    def _boom(provider: str, ceiling: float) -> tuple[bool, str]:
        raise AssertionError("prepaid providers must not use the plan-window check")

    store = RunStore(path=tmp_path / "runs.sqlite3")
    _spend(store, 1.0)
    guard = _guard(store, quota_check=_boom, allowlist_path=_allowlist(tmp_path))
    assert guard.can_run(_role("subq"))[0]
    assert guard.can_dispatch(_role("subq"), "subq")[0]


def test_prepaid_at_or_over_budget_refuses(tmp_path: Path) -> None:
    store = RunStore(path=tmp_path / "runs.sqlite3")
    _spend(store, 5.0)
    guard = _guard(store, allowlist_path=_allowlist(tmp_path))
    ok, reason = guard.can_run(_role("subq"))
    assert not ok and reason.startswith("quota:")
    ok, reason = guard.can_dispatch(_role("subq"), "subq")
    assert not ok and reason.startswith("quota:")


def test_prepaid_reservation_must_fit_under_the_budget(tmp_path: Path) -> None:
    store = RunStore(path=tmp_path / "runs.sqlite3")
    _spend(store, 4.5)
    guard = _guard(store, allowlist_path=_allowlist(tmp_path, budget=5.0, per_run=1.0))
    ok, reason = guard.can_dispatch(_role("subq"), "subq")
    assert not ok and "would exceed" in reason


def test_unlisted_prepaid_provider_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "allowlist.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "staff-prepaid-allowlist.v1",
                "providers": {"other": {"usd_per_day": 5.0}},
            }
        ),
        encoding="utf-8",
    )
    store = RunStore(path=tmp_path / "runs.sqlite3")
    guard = _guard(store, allowlist_path=path)
    ok, reason = guard.can_dispatch(_role("subq"), "subq")
    assert not ok and "allowlist" in reason


def test_non_prepaid_provider_still_uses_the_plan_window_check(tmp_path: Path) -> None:
    calls: list[tuple[str, float]] = []

    def _quota(provider: str, ceiling: float) -> tuple[bool, str]:
        calls.append((provider, ceiling))
        return False, f"{provider}: five_hour window at 99%"

    store = RunStore(path=tmp_path / "runs.sqlite3")
    guard = _guard(store, quota_check=_quota, allowlist_path=_allowlist(tmp_path))
    ok, reason = guard.can_dispatch(_role("claude"), "claude")
    assert not ok and reason == "quota: claude: five_hour window at 99%"
    assert calls and calls[0][0] == "claude"


def test_mixed_role_runs_when_any_provider_fits(tmp_path: Path) -> None:
    store = RunStore(path=tmp_path / "runs.sqlite3")
    guard = _guard(
        store,
        quota_check=lambda provider, ceiling: (False, f"{provider}: over {ceiling:g}%"),
        allowlist_path=_allowlist(tmp_path),
    )
    assert guard.can_run(_role("claude", "subq"))[0]
    assert not guard.can_run(_role("claude"))[0]


def test_default_wiring_uses_the_repo_allowlist(tmp_path: Path) -> None:
    allowance = prepaid_allowlist.allowance_for("subq")
    assert allowance is not None
    store = RunStore(path=tmp_path / "runs.sqlite3")
    guard = BudgetGuard(store, clock=lambda: _NOW, tz="UTC")
    assert guard.can_dispatch(_role("subq"), "subq")[0]
    _spend(store, allowance.usd_per_day)
    ok, reason = guard.can_dispatch(_role("subq"), "subq")
    assert not ok and reason.startswith("quota:")
