"""Dieter-approved preferred provider + ordered fallback chains per staff role (2026-11-13).

Published in ``config/staff_role_provider_chains.json``. Applied when a loaded role YAML
has no explicit ``retry.failover_chain`` (Repository_Management copies may lag RD).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from staff.provider_failover_config import FailoverStep, parse_role_failover_chain

log = logging.getLogger("dashboard.staff.role_provider_chains")

_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "staff_role_provider_chains.json"

# Lane prefixes → staff provider ids (code-reviewer author skip, #4251).
_BRANCH_PREFIX_TO_PROVIDER: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^claude[-/]", re.I), "claude"),
    (re.compile(r"^codex[-/]", re.I), "codex"),
    (re.compile(r"^cursor/", re.I), "cursor-agent"),
    (re.compile(r"^gemini[-/]", re.I), "antigravity"),
    (re.compile(r"^agy[-/]", re.I), "antigravity"),
    (re.compile(r"^ag[-/]", re.I), "antigravity"),
    # Qwen CLI lanes branch as ``qwen-<lane>/<topic>`` or ``qwen/<topic>`` (#4755).
    (re.compile(r"^qwen[-/]", re.I), "qwen"),
    # Grok CLI lanes branch as ``grok-<lane>/<topic>`` or ``grok/<topic>`` (#4784)
    # so Grok PRs are measured apart from the Cursor-hosted grok-* models.
    (re.compile(r"^grok[-/]", re.I), "grok"),
)


def _load_raw() -> dict[str, Any]:
    try:
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("staff_role_provider_chains.json unreadable (%s); enrichment disabled", exc)
        return {}
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=1)
def _config() -> dict[str, Any]:
    return _load_raw()


def reset_role_provider_chains_cache() -> None:
    _config.cache_clear()


def _config_str_set(key: str) -> frozenset[str]:
    """Normalised string entries of a list config key; non-strings never name anything."""
    raw = _config().get(key)
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(v.strip().lower() for v in raw if type(v) is str and v.strip())


def held_providers_for_role(role_name: str) -> frozenset[str]:
    """Repo-configured provider hold for ``role_name`` (#5646 option 2).

    ``held_providers`` in ``staff_role_provider_chains.json`` applies only to the
    roles named in ``held_provider_roles`` (the scheduled roles), so unscheduled
    roles keep their approved Antigravity fallbacks (#4888, #5066). The hold lives
    in the repo config, not a per-node ``STAFF_DISABLED_PROVIDERS`` env file.
    """
    norm = (role_name or "").strip().lower()
    if not norm or norm not in _config_str_set("held_provider_roles"):
        return frozenset()
    return _config_str_set("held_providers")


def unchanged_roles() -> frozenset[str]:
    raw = _config().get("unchanged_roles") or []
    return frozenset(str(r).strip().lower() for r in raw if str(r).strip())


def provider_default_model(provider: str) -> str | None:
    models = _config().get("provider_models") or {}
    if not isinstance(models, dict):
        return None
    raw = models.get(provider)
    if raw in (None, "", "default"):
        return None
    return str(raw).strip() or None


def approved_chain_for_role(role_name: str) -> tuple[str, ...] | None:
    """Ordered provider ids for ``role_name``, or None when policy does not apply."""
    norm = (role_name or "").strip().lower()
    if not norm or norm in unchanged_roles():
        return None
    roles = _config().get("roles") or {}
    if not isinstance(roles, dict):
        return None
    raw = roles.get(norm)
    if not isinstance(raw, list) or not raw:
        return None
    held = held_providers_for_role(norm)
    return tuple(str(p).strip() for p in raw if str(p).strip() and str(p).strip().lower() not in held)


def role_provider_model(role_name: str, provider: str) -> str | None:
    """Model for ``provider`` in ``role_name``: a ``role_provider_models`` override, else the provider default.

    Reviewer routing (#4888) pins models only the review role uses (Gemini 4 Neon, Grok 4.7
    backup), so the override is per role and never changes ``provider_models`` for other roles.
    """
    overrides = _config().get("role_provider_models") or {}
    role_models = overrides.get((role_name or "").strip().lower()) if isinstance(overrides, dict) else None
    raw = role_models.get(provider) if isinstance(role_models, dict) else None
    if raw not in (None, "", "default"):
        return str(raw).strip() or None
    return provider_default_model(provider)


def failover_steps_for_providers(providers: tuple[str, ...], role_name: str = "") -> tuple[FailoverStep, ...]:
    return tuple(FailoverStep(p, role_provider_model(role_name, p)) for p in providers)


def antigravity_restricted_repo_bases() -> frozenset[str]:
    raw = _config().get("antigravity_restricted_repo_bases") or []
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(str(r).strip() for r in raw if str(r).strip())


def is_antigravity_restricted_repo(repo: str) -> bool:
    """True when Gemini/antigravity must not be selected for ``repo``."""
    base = (repo or "").strip().rsplit("/", 1)[-1]
    if not base:
        return False
    return base in antigravity_restricted_repo_bases()


def filter_chain_for_repo(chain: tuple[FailoverStep, ...], repo: str) -> tuple[FailoverStep, ...]:
    if not chain or not is_antigravity_restricted_repo(repo):
        return chain
    return tuple(s for s in chain if s.provider != "antigravity")


def filter_chain_for_role(chain: tuple[FailoverStep, ...], role_name: str) -> tuple[FailoverStep, ...]:
    """Drop the role's repo-configured held providers from ``chain`` (#5646 option 2)."""
    if not chain:
        return chain
    held = held_providers_for_role(role_name)
    if not held:
        return chain
    return tuple(s for s in chain if s.provider.strip().lower() not in held)


# Independent code-reviewer providers: they carry no stake in the PR's changes (#5085).
_INDEPENDENT_REVIEW_PROVIDERS: frozenset[str] = frozenset({"claude", "antigravity"})


def _provider_in_cooldown(provider: str) -> bool:
    from staff.provider_cooldown import provider_in_cooldown  # noqa: PLC0415 - avoids an import cycle

    return provider_in_cooldown(provider)


def _reviewer_rank(provider: str, *, cooling: bool) -> int:
    if cooling:
        return 2
    return 0 if provider in _INDEPENDENT_REVIEW_PROVIDERS else 1


def prioritize_reviewer_providers(
    providers: tuple[str, ...],
    *,
    is_cooling: Callable[[str], bool] | None = None,
) -> tuple[str, ...]:
    """Stable code-reviewer order: usable independent reviewers, others, cooling last (#5085).

    A provider in an active cooldown (quota exhausted, capacity, rate limited) fails
    immediately when dispatched first, so it moves behind every usable provider.
    When all are cooling the policy order is kept: the launch path then reports
    ``providers_exhausted`` instead of an empty chain.
    """
    check = is_cooling or _provider_in_cooldown
    ranks = {p: _reviewer_rank(p, cooling=check(p)) for p in providers}
    if not ranks or all(rank == 2 for rank in ranks.values()):
        return providers
    return tuple(sorted(providers, key=lambda p: ranks[p]))


def prioritize_reviewer_chain(
    chain: tuple[FailoverStep, ...],
    *,
    is_cooling: Callable[[str], bool] | None = None,
) -> tuple[FailoverStep, ...]:
    """``prioritize_reviewer_providers`` for chain steps, keeping each step's model."""
    check = is_cooling or _provider_in_cooldown
    ranks = {s.provider: _reviewer_rank(s.provider, cooling=check(s.provider)) for s in chain}
    if not ranks or all(rank == 2 for rank in ranks.values()):
        return chain
    return tuple(sorted(chain, key=lambda s: ranks[s.provider]))


def infer_author_provider_from_branch(branch: str) -> str | None:
    """Best-effort author provider from lane branch prefix."""
    ref = (branch or "").strip()
    if not ref:
        return None
    for pattern, provider in _BRANCH_PREFIX_TO_PROVIDER:
        if pattern.search(ref):
            return provider
    return None


def _has_explicit_failover_chain(data: dict[str, Any]) -> bool:
    retry = data.get("retry")
    if isinstance(retry, dict) and retry.get("failover_chain"):
        return True
    return bool(data.get("failover_chain"))


_LEGACY_RM_PROVIDER_TRIPLE = frozenset({"codex", "cursor-agent", "claude"})
_LEGACY_ANTIGRAVITY_TRIPLE = frozenset({"claude", "codex", "antigravity"})
_POLICY_ENRICHABLE_PROVIDERS = frozenset({"claude", "codex", "cursor-agent", "antigravity"})


def _yaml_awaits_policy_enrichment(data: dict[str, Any], role_name: str) -> bool:
    """True when RM-style YAML has providers but no explicit failover chain yet."""
    raw = data.get("providers") or []
    if not isinstance(raw, list):
        return False
    provs = frozenset(str(p).strip().lower() for p in raw if str(p).strip())
    if not provs:
        return False
    if not provs.issubset(_POLICY_ENRICHABLE_PROVIDERS):
        return False
    if provs == _LEGACY_RM_PROVIDER_TRIPLE:
        return True
    if provs == _LEGACY_ANTIGRAVITY_TRIPLE:
        return True
    approved = approved_chain_for_role(role_name)
    if approved and provs == frozenset(approved):
        return True
    if role_name == "librarian" and provs == frozenset({"claude"}):
        return True
    return False


def _provider_is_held(entry: Any, held: frozenset[str]) -> bool:
    return isinstance(entry, dict) and str(entry.get("provider") or "").strip().lower() in held


def _role_model_owner(data: dict[str, Any]) -> str:
    """Provider the role-level ``model`` belongs to: the first explicit chain step, else ``providers[0]``."""
    chain = parse_role_failover_chain(data)
    if chain:
        return chain[0].provider.lower()
    providers = data.get("providers")
    if isinstance(providers, list) and providers:
        return str(providers[0]).strip().lower()
    return ""


def _strip_held_providers(data: dict[str, Any], held: frozenset[str]) -> dict[str, Any] | None:
    """Copy of ``data`` with held providers removed from providers and explicit chains.

    A role-level ``model`` owned by a held provider is dropped with it, so launch
    resolves the next provider's own tier model instead of rejecting a foreign one.
    Returns ``None`` when no held provider is present, so callers keep the
    original object (and its identity).
    """
    changed = False
    out = dict(data)
    providers = data.get("providers")
    if isinstance(providers, list):
        kept = [p for p in providers if str(p).strip().lower() not in held]
        if len(kept) != len(providers):
            out["providers"] = kept
            changed = True
    retry = data.get("retry")
    if isinstance(retry, dict):
        new_retry = dict(retry)
        chain_raw = retry.get("failover_chain")
        if isinstance(chain_raw, list):
            kept_chain = [s for s in chain_raw if not _provider_is_held(s, held)]
            if len(kept_chain) != len(chain_raw):
                new_retry["failover_chain"] = kept_chain
                changed = True
        fallback = retry.get("fallback_providers")
        if isinstance(fallback, list):
            kept_fb = [p for p in fallback if str(p).strip().lower() not in held]
            if len(kept_fb) != len(fallback):
                new_retry["fallback_providers"] = kept_fb
                changed = True
        if changed:
            out["retry"] = new_retry
    top_chain = data.get("failover_chain")
    if isinstance(top_chain, list):
        kept_top = [s for s in top_chain if not _provider_is_held(s, held)]
        if len(kept_top) != len(top_chain):
            out["failover_chain"] = kept_top
            changed = True
    if not changed:
        return None
    if _role_model_owner(data) in held:
        out.pop("model", None)
    return out


def enrich_role_provider_policy(data: dict[str, Any]) -> dict[str, Any]:
    """Copy-on-write: apply approved chains when the YAML has no explicit failover_chain.

    The repo-configured provider hold (#5646 option 2) applies first and even to
    explicit chains and unchanged (YAML-owned) roles; approved-chain enrichment
    then proceeds only when the YAML has no explicit chain left.
    """
    if not isinstance(data, dict):
        return data
    name = str(data.get("name") or "").strip().lower()
    work = data
    held = held_providers_for_role(name)
    if held:
        stripped = _strip_held_providers(data, held)
        if stripped is not None:
            work = stripped
            if _has_explicit_failover_chain(work):
                return work
    chain = approved_chain_for_role(name)
    if chain is None:
        return work
    if _has_explicit_failover_chain(work):
        return work
    # The pre-hold shape counts too: stripping must not hide a legacy provider set.
    if not (_yaml_awaits_policy_enrichment(work, name) or _yaml_awaits_policy_enrichment(data, name)):
        return work
    out = dict(work)
    out["providers"] = list(chain)
    steps = [
        {"provider": s.provider, **({"model": s.model} if s.model else {})}
        for s in failover_steps_for_providers(chain, name)
    ]
    retry = dict(out["retry"]) if isinstance(out.get("retry"), dict) else {}
    retry.setdefault("max_attempts", 3)
    retry["failover_chain"] = steps
    retry["fallback_providers"] = list(chain[1:])
    out["retry"] = retry
    return out


def all_implemented_chains_table() -> list[tuple[str, str]]:
    """Role name and comma-separated chain for reports and tests."""
    roles = _config().get("roles") or {}
    if not isinstance(roles, dict):
        return []
    rows = [(str(k), ", ".join(str(p) for p in v)) for k, v in sorted(roles.items()) if isinstance(v, list)]
    for name in sorted(unchanged_roles()):
        rows.append((name, "(unchanged in policy)"))
    return rows
