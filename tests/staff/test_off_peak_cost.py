"""Tests for staff.off_peak_cost (WP5 Off-Peak Cost-Aware Scheduler #5041)."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from staff.off_peak_cost import (
    OFF_PEAK_PROVIDERS,
    is_off_peak,
    off_peak_cost_rank,
    promote_off_peak_providers,
)
from staff.plan import RunRequest
from staff.provider_failover_config import FailoverStep, reset_failover_config_cache, resolve_failover_chain

from staff.roles import RoleSpec

LA = ZoneInfo("America/Los_Angeles")


def dt(iso: str) -> datetime:
    """Parse an ISO string in America/Los_Angeles."""
    return datetime.fromisoformat(iso).replace(tzinfo=LA)


class TestIsOffPeak:
    """Off-peak is 22:00-06:00 PT on weekdays and all day at the weekend."""

    def test_weekday_late_night_is_off_peak(self) -> None:
        assert is_off_peak(dt("2026-12-08T23:00:00")) is True

    def test_weekday_early_morning_is_off_peak(self) -> None:
        assert is_off_peak(dt("2026-12-09T05:00:00")) is True

    def test_weekday_business_hours_are_peak(self) -> None:
        assert is_off_peak(dt("2026-12-09T14:00:00")) is False

    def test_saturday_is_off_peak(self) -> None:
        assert is_off_peak(dt("2026-12-12T14:00:00")) is True

    def test_sunday_is_off_peak(self) -> None:
        assert is_off_peak(dt("2026-12-13T02:00:00")) is True

    def test_exact_boundary_2200_is_off_peak(self) -> None:
        assert is_off_peak(dt("2026-12-09T22:00:00")) is True

    def test_exact_boundary_0600_is_peak(self) -> None:
        assert is_off_peak(dt("2026-12-09T06:00:00")) is False


class TestOffPeakCostRank:
    """Cost rank penalises peak-time use of the eligible providers."""

    def test_off_peak_eligible_providers_are_cheaper(self) -> None:
        now = dt("2026-12-09T23:00:00")
        assert off_peak_cost_rank("ollama", now) < off_peak_cost_rank("claude", now)
        assert off_peak_cost_rank("deepseek-api", now) < off_peak_cost_rank("claude", now)
        assert off_peak_cost_rank("qwen", now) < off_peak_cost_rank("claude", now)

    def test_ineligible_providers_keep_original_order(self) -> None:
        now = dt("2026-12-09T23:00:00")
        a = off_peak_cost_rank("claude", now)
        b = off_peak_cost_rank("codex", now)
        c = off_peak_cost_rank("antigravity", now)
        # All ineligible providers receive the same penalty during off-peak,
        # so their relative order is preserved by input position.
        assert a == b == c

    def test_peak_time_eligible_providers_are_not_promoted(self) -> None:
        now = dt("2026-12-09T14:00:00")
        assert off_peak_cost_rank("ollama", now) == off_peak_cost_rank("claude", now)
        assert off_peak_cost_rank("qwen", now) == off_peak_cost_rank("claude", now)


class TestPromoteOffPeakProviders:
    """Reordering puts eligible providers first during off-peak only."""

    def test_off_peak_moves_eligible_providers_to_front(self) -> None:
        chain = [
            FailoverStep("claude"),
            FailoverStep("codex"),
            FailoverStep("ollama"),
            FailoverStep("deepseek-api"),
            FailoverStep("qwen"),
        ]
        result = promote_off_peak_providers(chain, dt("2026-12-09T23:00:00"))
        assert [s.provider for s in result] == [
            "ollama",
            "deepseek-api",
            "qwen",
            "claude",
            "codex",
        ]

    def test_peak_time_leaves_chain_unchanged(self) -> None:
        chain = [
            FailoverStep("claude"),
            FailoverStep("codex"),
            FailoverStep("ollama"),
        ]
        result = promote_off_peak_providers(chain, dt("2026-12-09T14:00:00"))
        assert [s.provider for s in result] == ["claude", "codex", "ollama"]

    def test_off_peak_preserves_model_attachments(self) -> None:
        chain = [
            FailoverStep("claude", "opus-5"),
            FailoverStep("ollama", "glm-5.3-flash:cloud"),
        ]
        result = promote_off_peak_providers(chain, dt("2026-12-09T23:00:00"))
        assert result[0] == FailoverStep("ollama", "glm-5.3-flash:cloud")
        assert result[1] == FailoverStep("claude", "opus-5")


class TestResolveFailoverChainCostAware:
    """resolve_failover_chain can reorder for scheduler cost awareness."""

    def _role(self, providers: tuple[str, ...]) -> object:
        """Minimal role-like object for resolve_failover_chain."""
        return type(
            "FakeRole",
            (),
            {
                "name": "test-role",
                "providers": providers,
                "model": None,
                "failover_chain": (),
                "code_read_only": False,
            },
        )()

    def test_cost_aware_off_peak_reorders(self) -> None:
        role = self._role(("claude", "codex", "ollama", "deepseek-api", "qwen"))
        chain = resolve_failover_chain(
            role,
            requested_provider=None,
            repo="",
            cost_aware=True,
            now=dt("2026-12-09T23:00:00"),
        )
        providers = [s.provider for s in chain]
        assert providers[:3] == ["ollama", "deepseek-api", "qwen"]
        assert set(providers[3:]) == {"claude", "codex"}

    def test_cost_aware_peak_keeps_default_order(self) -> None:
        # The default failover chain order is codex, claude, anthropic-api, ...
        # When only claude/codex/ollama are allowed, the resolved chain is
        # codex, claude, ollama. Cost awareness must not change that in peak.
        role = self._role(("claude", "codex", "ollama"))
        chain = resolve_failover_chain(
            role,
            requested_provider=None,
            repo="",
            cost_aware=True,
            now=dt("2026-12-09T14:00:00"),
        )
        assert [s.provider for s in chain] == ["codex", "claude", "ollama"]

    def test_cost_aware_false_keeps_default_order(self) -> None:
        role = self._role(("claude", "codex", "ollama"))
        chain = resolve_failover_chain(
            role,
            requested_provider=None,
            repo="",
            cost_aware=False,
            now=dt("2026-12-09T23:00:00"),
        )
        assert [s.provider for s in chain] == ["codex", "claude", "ollama"]


@pytest.mark.parametrize("provider", ["ollama", "deepseek-api", "qwen"])
def test_off_peak_providers_contains_eligible_ids(provider: str) -> None:
    assert provider in OFF_PEAK_PROVIDERS


def _make_role(providers: tuple[str, ...]) -> RoleSpec:
    return RoleSpec(name="worker", title="Worker", providers=providers)


def _make_adapter(provider: str, *, installed: bool = True) -> MagicMock:
    from staff.adapters import ADAPTERS, ProviderAdapter

    real = ADAPTERS.get(provider)
    return MagicMock(
        spec=ProviderAdapter,
        provider_id=provider,
        executable=f"{provider}-test-cli",
        argv=("-p", "{prompt}"),
        default_model=real.default_model if real else None,
        models=real.models if real else (),
        prompt_via_stdin=False,
        json_lines=True,
        max_concurrency=1,
        unattended=True,
        installed=lambda: installed,
    )


class TestFailoverDispatchCostAware:
    """Scheduler-triggered dispatch passes cost_aware into chain resolution."""

    @pytest.fixture(autouse=True)
    def _reset(self) -> None:
        reset_failover_config_cache()

    def _patcher(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from staff import failover_dispatch

        monkeypatch.setattr(failover_dispatch, "_provider_auth_blocks", lambda provider, machine: False)
        monkeypatch.setattr(failover_dispatch, "provider_in_cooldown", lambda provider: False)
        monkeypatch.setattr(failover_dispatch.quota_mod, "ceiling_percent", lambda value: None)
        monkeypatch.setattr(failover_dispatch.quota_mod, "headroom", lambda provider, ceiling: (True, ""))

    def test_scheduler_run_off_peak_prefers_eligible_provider(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from staff.failover_dispatch import resolve_provider_and_model

        self._patcher(monkeypatch)
        adapters = {
            "claude": _make_adapter("claude"),
            "codex": _make_adapter("codex"),
            "ollama": _make_adapter("ollama"),
            "deepseek-api": _make_adapter("deepseek-api"),
            "qwen": _make_adapter("qwen"),
        }
        role = _make_role(("claude", "codex", "ollama", "deepseek-api", "qwen"))
        req = RunRequest(role="worker", prompt="task", requested_by="scheduler")

        # Patch the off-peak clock so the test is deterministic regardless of
        # the machine's local time.
        from staff import off_peak_cost

        monkeypatch.setattr(off_peak_cost, "is_off_peak", lambda when, tz=None: True)

        pick = resolve_provider_and_model(adapters, "local", req, role)
        assert pick.provider in OFF_PEAK_PROVIDERS

    def test_non_scheduler_run_keeps_default_chain(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from staff.failover_dispatch import resolve_provider_and_model

        self._patcher(monkeypatch)
        adapters = {
            "claude": _make_adapter("claude"),
            "codex": _make_adapter("codex"),
            "ollama": _make_adapter("ollama"),
        }
        role = _make_role(("claude", "codex", "ollama"))
        req = RunRequest(role="worker", prompt="task", requested_by="operator")

        pick = resolve_provider_and_model(adapters, "local", req, role)
        # Default failover chain order is codex, claude, ... so codex wins.
        assert pick.provider == "codex"

    def test_explicit_provider_overrides_cost_aware_reorder(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from staff.failover_dispatch import resolve_provider_and_model

        self._patcher(monkeypatch)
        adapters = {
            "claude": _make_adapter("claude"),
            "codex": _make_adapter("codex"),
            "ollama": _make_adapter("ollama"),
        }
        role = _make_role(("claude", "codex", "ollama"))
        req = RunRequest(role="worker", provider="claude", prompt="task", requested_by="scheduler")

        pick = resolve_provider_and_model(adapters, "local", req, role)
        assert pick.provider == "claude"
