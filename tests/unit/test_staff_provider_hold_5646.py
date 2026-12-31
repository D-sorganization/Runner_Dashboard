"""Issue 5646 option 2: a repo-configured provider hold for scheduled roles.

Owner decision option 1 (PR 5649) removed Antigravity from the fleet-watch
policy chain. Option 2 keeps the hold in ``config/staff_role_provider_chains.json``
(not a per-node ``STAFF_DISABLED_PROVIDERS`` env file) and applies it during
chain enrichment and failover-chain resolution, so a scheduled role whose
YAML carries an explicit Antigravity-first chain still cannot pick it.
"""

from __future__ import annotations

import pytest
from staff.provider_failover_config import resolve_failover_chain
from staff.role_provider_chains import (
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
    )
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
