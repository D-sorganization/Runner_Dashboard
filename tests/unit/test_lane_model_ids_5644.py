"""Issue 5644 item 1 (vocabulary slice): lane-declared model ids validate.

Lanes declare ``claude-opus-5-6`` and ``agy/gemini-4-neon-high`` (#5616 replay
in #5644), but neither id was in the staff validation vocabulary, so a role or
tier row naming them failed closed for the wrong reason. ``gpt-6.3-astra`` and
``claude-sonnet-5-6`` already validate (``test_staff_model_tiers_core``); this
pins the two missing ids and the fail-closed contract for wrong-typed inputs.
Tier *routing* defaults are unchanged: adding ids to ``staff_model_tiers.json``
rows remains blocked on #5616 (#5660).
"""

from __future__ import annotations

import math

import pytest
from staff.model_tiers import allowed_models_for_provider, validate_role_model

pytestmark = pytest.mark.unit


def test_claude_opus_5_6_validates_for_claude_provider() -> None:
    assert "claude-opus-5-6" in allowed_models_for_provider("claude")
    assert validate_role_model("claude", "claude-opus-5-6") == []


def test_gemini_4_neon_high_validates_for_antigravity_provider() -> None:
    assert "gemini-4-neon-high" in allowed_models_for_provider("antigravity")
    assert validate_role_model("antigravity", "gemini-4-neon-high") == []


def test_lane_ids_present_in_provider_registry() -> None:
    """The dashboard provider registry lists the same lane-declared ids."""
    from agent_remediation.provider_registry import PROVIDER_REGISTRY

    by_id = {entry.dashboard_id: entry.models for entry in PROVIDER_REGISTRY}
    assert "claude-opus-5-6" in by_id["claude_code_cli"]
    antigravity_models = next(models for dashboard_id, models in by_id.items() if "antigravity" in dashboard_id)
    assert "gemini-4-neon-high" in antigravity_models


@pytest.mark.parametrize("provider_id", [True, 123, None, "", float("nan")])
def test_allowed_models_rejects_wrong_typed_provider(provider_id: object) -> None:
    """Precondition: a non-str or blank provider names no models (fail closed)."""
    assert allowed_models_for_provider(provider_id) == frozenset()  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_model", [True, 123, float("nan"), float("inf")])
def test_validate_role_model_rejects_wrong_typed_model(bad_model: object) -> None:
    """Postcondition: bool/NaN/inf/int models are problems, never coerced ids."""
    assert validate_role_model("claude", bad_model) != []  # type: ignore[arg-type]


def test_validate_role_model_rejects_wrong_typed_provider() -> None:
    assert validate_role_model(True, "sonnet") != []  # type: ignore[arg-type]
    assert validate_role_model("claude", None) == []
    assert math.isnan(float("nan"))  # parametrize values really are NaN/inf above
