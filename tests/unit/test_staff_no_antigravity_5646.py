"""Issue 5646 option 1: scheduled staff roles must not choose Antigravity.

Temporary owner hold until the owner says Gemini usage has caught up.
fleet-watch mirrors its Repository_Management YAML: Claude Sonnet first,
then the remaining non-Antigravity entries in their existing order.
rd-barb stays an unchanged (YAML-owned) role with no Antigravity entry.
"""

from __future__ import annotations

import pytest
from staff.role_provider_chains import (
    approved_chain_for_role,
    failover_steps_for_providers,
    reset_role_provider_chains_cache,
    unchanged_roles,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_cfg() -> None:
    reset_role_provider_chains_cache()


def test_fleet_watch_chain_has_no_antigravity_and_leads_with_claude() -> None:
    chain = approved_chain_for_role("fleet-watch")
    assert chain is not None
    assert "antigravity" not in chain
    assert chain == ("claude", "codex", "cursor-agent")


def test_fleet_watch_claude_model_is_sonnet() -> None:
    chain = approved_chain_for_role("fleet-watch")
    assert chain is not None
    steps = {s.provider: s.model for s in failover_steps_for_providers(chain, "fleet-watch")}
    assert steps.get("claude") == "claude-sonnet-5-6"


def test_rd_barb_stays_yaml_owned_without_antigravity_policy() -> None:
    assert "rd-barb" in unchanged_roles()
    assert approved_chain_for_role("rd-barb") is None
