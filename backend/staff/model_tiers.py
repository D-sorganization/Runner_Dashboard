"""Task-complexity model tiers for staff runs (#2047).

Tier tables live in ``config/staff_model_tiers.json``. Models are validated
against each provider adapter's known CLI ids (see ``allowed_models_for_provider``).
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from model_catalog import DEFAULT_SEED_CATALOG, catalog_models_for_provider, normalize_catalog_provider
from staff.adapters import ADAPTERS, ProviderAdapter
from staff.provider_defaults import default_model_for_provider

log = logging.getLogger("dashboard.staff.model_tiers")

TierName = Literal["routine", "standard", "complex"]
TIER_NAMES: tuple[TierName, ...] = ("routine", "standard", "complex")

_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "staff_model_tiers.json"

# ``models_by_tier.*.anthropic-api`` uses ``sonnet`` at every tier: ``allowed_models_for_provider``
# only admits catalog ids, and the anthropic-api adapter/catalog exposes ``sonnet`` today.
# ``backend/staff/pricing.py`` still lists ``opus-5`` as the billing default for cost estimates,
# but that id is not in the launch catalog yet — wiring tier escalation to opus belongs in #3123
# / #4267 follow-on once the adapter catalog includes it.

# Claude Code CLI short names used in staff (``review.py``, ``test_staff_chat.py``), plus
# claude-opus-5-5 (the Grok-offload epic's #3295 S2 default role-override model). Validation
# only -- ``ProviderAdapter.build_command`` gates on ``adapter.models`` directly, which stays
# empty for claude so these aliases keep resolving through the CLI's own model names.
_CLAUDE_CLI_ALIASES = frozenset(
    {
        "haiku",
        "sonnet",
        "opus",
        "claude-opus-5-5",
        "claude-opus-5-6",
        "claude-haiku-5-5",
        "claude-sonnet-5-6",
        "claude-sonnet-5-5",
        "claude-fable-5-2",
        "claude-fable-5-1",
    }
)
# Validation only, like the sets above: agy lanes declare ``gemini-4-neon-high``
# (#5644 item 1) but the antigravity catalog/adapter list only the base id.
_ANTIGRAVITY_CLI_MODELS = frozenset({"gemini-4-neon-high"})
_CODEX_CLI_MODELS = frozenset(
    {"gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra"}
)


def allowed_models_for_provider(provider_id: str, adapter: ProviderAdapter | None = None) -> frozenset[str]:
    """CLI-accepted model ids for validation (fail closed on unknown).

    Precondition: ``provider_id`` is a non-blank ``str``; anything else
    (bool/int/None/NaN) names no provider and returns an empty set.
    """
    if not isinstance(provider_id, str) or not provider_id.strip():
        return frozenset()
    adapter = adapter or ADAPTERS.get(provider_id)
    allowed: set[str] = set(catalog_models_for_provider(provider_id))
    canonical = normalize_catalog_provider(provider_id)
    if canonical:
        # Tier tables are static; always accept the seed catalog even when a live CLI
        # probe narrows the in-memory cache (common on CI runners).
        allowed.update(DEFAULT_SEED_CATALOG.get(canonical, ()))
    if adapter is not None:
        allowed.update(adapter.models)
        if adapter.default_model:
            allowed.add(adapter.default_model)
    repo = default_model_for_provider(provider_id)
    if repo:
        allowed.add(repo)
    if provider_id == "claude":
        allowed.update(_CLAUDE_CLI_ALIASES)
    if provider_id == "codex":
        allowed.update(_CODEX_CLI_MODELS)
    if provider_id == "antigravity":
        allowed.update(_ANTIGRAVITY_CLI_MODELS)
    return frozenset(m for m in allowed if m)


@lru_cache(maxsize=1)
def _load_tier_config() -> dict[str, Any]:
    try:
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("staff_model_tiers.json unreadable (%s)", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _tier_order() -> tuple[TierName, ...]:
    raw = _load_tier_config().get("tier_order")
    if isinstance(raw, list):
        order = tuple(t for t in raw if t in TIER_NAMES)
        if order:
            return order  # type: ignore[return-value]
    return TIER_NAMES


def validate_tier_config() -> list[str]:
    """Return problems with the tier table (empty when valid)."""
    problems: list[str] = []
    table = _load_tier_config().get("models_by_tier")
    if not isinstance(table, dict):
        return ["models_by_tier must be an object"]
    for tier, providers in table.items():
        if tier not in TIER_NAMES:
            problems.append(f"unknown tier {tier!r}")
            continue
        if not isinstance(providers, dict):
            problems.append(f"models_by_tier.{tier} must be an object")
            continue
        for pid, model in providers.items():
            if pid not in ADAPTERS:
                problems.append(f"models_by_tier.{tier}.{pid} is not a staff provider")
                continue
            mid = str(model).strip()
            if not mid:
                problems.append(f"models_by_tier.{tier}.{pid} is empty")
                continue
            allowed = allowed_models_for_provider(pid)
            if mid not in allowed:
                problems.append(
                    f"models_by_tier.{tier}.{pid} model {mid!r} is not allowed "
                    f"(known: {', '.join(sorted(allowed)[:8])}…)"
                )
    return problems


def normalize_tier(value: str | None, *, default: TierName = "routine") -> TierName:
    text = (value or default).strip().lower()
    if text in TIER_NAMES:
        return text  # type: ignore[return-value]
    return default


def model_for_provider_tier(provider_id: str, tier: TierName) -> str | None:
    table = _load_tier_config().get("models_by_tier") or {}
    block = table.get(tier) if isinstance(table, dict) else None
    if not isinstance(block, dict):
        return None
    raw = block.get(provider_id)
    return str(raw).strip() if raw not in (None, "") else None


def next_tier_up(tier: TierName) -> TierName | None:
    order = _tier_order()
    try:
        idx = order.index(tier)
    except ValueError:
        return None
    if idx + 1 >= len(order):
        return None
    return order[idx + 1]


def validate_role_model(provider_id: str, model: str | None) -> list[str]:
    if model is not None and not isinstance(model, str):
        return [f"model {model!r} is not a string model id"]
    if not model or not model.strip():
        return []
    mid = str(model).strip()
    allowed = allowed_models_for_provider(provider_id)
    if mid not in allowed:
        return [f"model {mid!r} is not valid for provider {provider_id!r}"]
    return []


def validate_role_tier(tier: str | None) -> list[str]:
    if tier is None or not str(tier).strip():
        return []
    if str(tier).strip().lower() not in TIER_NAMES:
        return [f"tier {tier!r} must be one of {', '.join(TIER_NAMES)}"]
    return []


def reset_tier_config_cache() -> None:
    _load_tier_config.cache_clear()
