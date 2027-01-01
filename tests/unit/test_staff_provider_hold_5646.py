"""Issue 5646 option 2: a repo-configured provider hold for scheduled roles.

Owner decision option 1 (PR 5649) removed Antigravity from the fleet-watch
policy chain. Option 2 keeps the hold in ``config/staff_role_provider_chains.json``
(not a per-node ``STAFF_DISABLED_PROVIDERS`` env file) and applies it during
chain enrichment and failover-chain resolution, so a scheduled role whose
YAML carries an explicit Antigravity-first chain still cannot pick it.
"""

from __future__ import annotations

import pytest
from staff.adapters import ADAPTERS
from staff.failover_dispatch import select_provider_from_chain
from staff.model_tiers import model_for_provider_tier
from staff.plan import RunRequest
from staff.provider_cooldown import reset_provider_cooldowns
from staff.provider_failover_config import reset_failover_config_cache, resolve_failover_chain
from staff.role_provider_chains import (
    approved_chain_for_role,
    enrich_role_provider_policy,
    held_providers_for_role,
    reset_role_provider_chains_cache,
)
from staff.role_spec import parse_role

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_cfg() -> None:
    reset_role_provider_chains_cache()


def test_config_holds_antigravity_for_scheduled_roles() -> None:
    assert held_providers_for_role("fleet-watch") == frozenset({"antigravity"})
    assert held_providers_for_role("rd-barb") == frozenset({"antigravity"})


def test_hold_does_not_apply_to_unscheduled_roles() -> None:
    """#4888/#5066 intentionally keep Antigravity reviewer/remediation fallbacks."""
    assert held_providers_for_role("code-reviewer") == frozenset()
    assert held_providers_for_role("pr-remediator") == frozenset()
    assert held_providers_for_role("pm-gasification") == frozenset()
    assert held_providers_for_role("") == frozenset()


def test_enrich_strips_held_provider_from_explicit_chain() -> None:
    """An explicit YAML failover chain (the pre-#5649 fleet-watch shape) loses the held provider."""
    raw = {
        "name": "fleet-watch",
        "title": "Fleet Watch",
        "providers": ["antigravity", "cursor-agent", "codex"],
        "model": "gemini-helium",
        "retry": {
            "failover_chain": [
                {"provider": "antigravity", "model": "gemini-helium"},
                {"provider": "cursor-agent"},
                {"provider": "codex"},
            ]
        },
    }
    enriched = enrich_role_provider_policy(raw)
    assert enriched is not raw
    assert enriched["providers"] == ["cursor-agent", "codex"]
    assert [s["provider"] for s in enriched["retry"]["failover_chain"]] == ["cursor-agent", "codex"]
    # The caller's dict is untouched (copy-on-write).
    assert raw["providers"][0] == "antigravity"


def test_enrich_strips_held_provider_from_unchanged_role() -> None:
    """rd-barb is YAML-owned (unchanged_roles), so enrichment alone must not skip the hold."""
    raw = {
        "name": "rd-barb",
        "title": "RD Barb",
        "providers": ["antigravity", "claude"],
        "retry": {"failover_chain": [{"provider": "antigravity"}, {"provider": "claude"}]},
    }
    enriched = enrich_role_provider_policy(raw)
    assert enriched["providers"] == ["claude"]
    assert [s["provider"] for s in enriched["retry"]["failover_chain"]] == ["claude"]


def test_enrich_returns_input_unchanged_when_no_held_provider_present() -> None:
    raw = {"name": "rd-barb", "title": "Barb", "providers": ["claude"]}
    assert enrich_role_provider_policy(raw) is raw


def test_resolve_chain_drops_held_provider_for_rd_barb() -> None:
    """Resolution is the dispatch entry point: even an unenriched YAML-owned role drops the hold."""
    role = parse_role(
        {
            "name": "rd-barb",
            "title": "RD Barb",
            "providers": ["antigravity", "claude", "codex"],
            "retry": {
                "failover_chain": [
                    {"provider": "antigravity", "model": "gemini-helium"},
                    {"provider": "claude"},
                    {"provider": "codex"},
                ]
            },
        },
        "rd-barb.yml",
        enrich_policy=False,
    )
    assert role.providers[0] == "antigravity"
    chain = resolve_failover_chain(role, repo="Runner_Dashboard")
    assert [s.provider for s in chain] == ["claude", "codex"]


def test_resolve_chain_keeps_antigravity_fallback_for_pr_remediator() -> None:
    role = parse_role(
        {
            "name": "pr-remediator",
            "title": "PR Remediator",
            "providers": ["codex", "cursor-agent", "claude", "antigravity"],
            "retry": {
                "failover_chain": [
                    {"provider": "codex"},
                    {"provider": "cursor-agent"},
                    {"provider": "claude"},
                    {"provider": "antigravity", "model": "gemini-helium"},
                ]
            },
        },
        "pr-remediator.yml",
    )
    chain = resolve_failover_chain(role, repo="Runner_Dashboard")
    assert [s.provider for s in chain] == ["codex", "cursor-agent", "claude", "antigravity"]


def test_held_provider_config_ignores_malformed_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    """DbC: only string entries in list config count; bool/int/None never name a provider."""
    from staff import role_provider_chains as rpc

    monkeypatch.setattr(
        rpc,
        "_config",
        lambda: {
            "held_providers": ["Antigravity", " codex ", True, 7, None, ""],
            "held_provider_roles": ["Fleet-Watch", False, None],
        },
    )
    assert held_providers_for_role("fleet-watch") == frozenset({"antigravity", "codex"})
    assert held_providers_for_role("rd-barb") == frozenset()


def _launch(monkeypatch: pytest.MonkeyPatch, data: dict) -> tuple[str, str | None]:
    """Provider and model an issue-scoped launch of ``data`` resolves to."""
    from dataclasses import replace

    import provider_switch

    from staff import failover_dispatch

    reset_failover_config_cache()
    reset_provider_cooldowns()
    monkeypatch.setattr(failover_dispatch, "_provider_auth_blocks", lambda provider, machine: False)
    monkeypatch.setattr(provider_switch, "is_disabled", lambda provider: False)
    # Hermetic adapters: installed() probes the host PATH, so the real ADAPTERS
    # make this test pass only on nodes with every CLI installed (CI has none).
    adapters = {
        pid: replace(adapter, installed_override=lambda: True)
        for pid, adapter in ADAPTERS.items()
        if pid in {"antigravity", "cursor-agent", "codex"}
    }
    role = parse_role(data, f"{data['name']}.yml")
    provider, model, _tier, _skipped = select_provider_from_chain(
        adapters,
        role,
        req=RunRequest(role=role.name, repo="Runner_Dashboard", issue=5646),
        requested_provider=None,
        ceiling=None,
        quota_headroom=lambda provider, ceiling: True,
    )
    return provider, model


@pytest.mark.parametrize("role_name", ["fleet-watch", "rd-barb"])
@pytest.mark.parametrize("explicit_chain", [True, False])
def test_launch_does_not_carry_held_primary_model_to_next_provider(
    monkeypatch: pytest.MonkeyPatch, role_name: str, explicit_chain: bool
) -> None:
    """The role ``model`` belongs to the primary; holding the primary must drop it too."""
    data: dict = {
        "name": role_name,
        "title": role_name,
        "providers": ["antigravity", "cursor-agent", "codex"],
        "model": "gemini-helium",
    }
    if explicit_chain:
        data["retry"] = {
            "failover_chain": [
                {"provider": "antigravity", "model": "gemini-helium"},
                {"provider": "cursor-agent"},
                {"provider": "codex"},
            ]
        }
    else:
        # No codex: the default chain would otherwise lead with it and hide the leak.
        data["providers"] = ["antigravity", "cursor-agent"]
    provider, model = _launch(monkeypatch, data)
    assert provider != "antigravity"
    assert model == model_for_provider_tier(provider, "routine")
    # No later step may inherit it either (a cooldown or quota miss would pick that step).
    chain = resolve_failover_chain(parse_role(data, f"{role_name}.yml"))
    assert "gemini-helium" not in [s.model for s in chain]
    assert data["model"] == "gemini-helium"


def test_hold_keeps_role_model_when_primary_is_not_held() -> None:
    """An explicit chain names the primary, even when ``providers[0]`` is the held one."""
    raw = {
        "name": "rd-barb",
        "title": "RD Barb",
        "providers": ["antigravity", "claude"],
        "model": "claude-opus-5-5",
        "retry": {"failover_chain": [{"provider": "claude"}, {"provider": "antigravity"}]},
    }
    assert enrich_role_provider_policy(raw)["model"] == "claude-opus-5-5"


def test_hold_does_not_stop_policy_enrichment_of_a_legacy_provider_set() -> None:
    """Stripping the held provider must not hide the legacy shape that selects the approved chain."""
    raw = {"name": "fleet-watch", "title": "Fleet Watch", "providers": ["claude", "codex", "antigravity"]}
    approved = approved_chain_for_role("fleet-watch")
    assert approved is not None
    assert "antigravity" not in approved
    assert tuple(enrich_role_provider_policy(raw)["providers"]) == approved
