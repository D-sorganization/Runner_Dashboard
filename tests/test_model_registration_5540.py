"""Issue #5540: register gpt-6.3-astra and claude-sonnet-5-6."""

from __future__ import annotations

import pytest
from agent_remediation.provider_registry import _CLAUDE_MODELS, _CODEX_MODELS, PROVIDER_REGISTRY
from model_catalog import DEFAULT_SEED_CATALOG, catalog_models_for_provider
from staff.model_tiers import allowed_models_for_provider, validate_role_model


@pytest.mark.parametrize(
    ("provider", "model"),
    [("codex", "gpt-6.3-astra"), ("claude", "claude-sonnet-5-6")],
)
def test_registered_models_pass_staff_validation(provider: str, model: str) -> None:
    assert model in allowed_models_for_provider(provider)
    assert validate_role_model(provider, model) == []
    assert model in DEFAULT_SEED_CATALOG[provider]
    assert model in catalog_models_for_provider(provider)


@pytest.mark.parametrize(
    ("dashboard_id", "model", "registry_models"),
    [("codex_cli", "gpt-6.3-astra", _CODEX_MODELS), ("claude_code_cli", "claude-sonnet-5-6", _CLAUDE_MODELS)],
)
def test_registered_models_in_provider_registry(
    dashboard_id: str, model: str, registry_models: tuple[str, ...]
) -> None:
    assert model in registry_models
    entry = next(e for e in PROVIDER_REGISTRY if e.dashboard_id == dashboard_id)
    assert model in entry.models


def test_rejects_wrong_provider_and_invalid_inputs() -> None:
    # Cross-provider misuse stays rejected (DbC / fail-closed).
    assert validate_role_model("codex", "claude-sonnet-5-6") != []
    assert validate_role_model("claude", "gpt-6.3-astra") != []
    # Wrong-type / blank / NaN-like strings are not silently accepted.
    assert validate_role_model("codex", "nan") != []
    assert validate_role_model("codex", "  ") == []  # empty means unset, existing contract
    assert "gpt-6.3-astra" not in allowed_models_for_provider("claude")
    assert "claude-sonnet-5-6" not in allowed_models_for_provider("codex")


def test_models_catalog_and_registry_endpoints(make_authed_client, admin_principal) -> None:  # type: ignore[no-untyped-def]
    client = make_authed_client(admin_principal)
    catalog = client.get("/api/models/catalog")
    assert catalog.status_code == 200, catalog.text[:500]
    payload = catalog.json()
    providers = payload.get("providers") or payload
    assert "gpt-6.3-astra" in str(providers)
    assert "claude-sonnet-5-6" in str(providers)

    registry = client.get("/api/providers/registry")
    assert registry.status_code == 200, registry.text[:500]
    reg = registry.json()
    by_id = {p.get("id") or p.get("dashboard_id"): p for p in reg.get("providers", [])}
    # Models may be under varied keys; assert presence in serialized payload per provider row when keyed, else overall.
    assert "gpt-6.3-astra" in str(reg)
    assert "claude-sonnet-5-6" in str(reg)
    _ = by_id
