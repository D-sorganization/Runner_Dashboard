"""Unified role-manifest schema and subscription-CLI failover validator (#3695).

Pure, dormant-safe contract: validates declarative YAML manifests for the
ported Grok Bot roles. No live traffic, scheduler, or runtime mutation.
All guards use explicit ``raise`` (no ``assert``) so behavior is identical
under ``python -O``. ``RoleManifest.__post_init__`` revalidates every
field, so a forged direct construction cannot bypass the YAML parser.
"""

from __future__ import annotations

import math
import re
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from enum import StrEnum

import yaml

from backend.staff.quota import BILLING

_ROLE_PROVIDER_BILLING_IDS = {
    "codex-cli": "codex",
    "claude-cli": "claude",
    "gemini-cli": "gemini",
    "cursor-agent": "cursor-agent",
}
APPROVED_PROVIDERS: frozenset[str] = frozenset(
    role_id for role_id, provider_id in _ROLE_PROVIDER_BILLING_IDS.items() if BILLING.get(provider_id) == "subscription"
)
REQUIRED_HOLD_GUARDS: frozenset[str] = frozenset(
    {"C3", "sidekick-packaging", "assessment-board-gate", "rd-deploy-hold-2657"}
)
MAX_BUDGET_CAP_USD = 50.0
_ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,48}\Z")
_CRON_TOKEN_RE = re.compile(r"^[A-Za-z0-9*,/\-]+\Z")

_REQUIRED_KEYS = frozenset(
    {
        "role_id",
        "scope",
        "cron",
        "reports_to",
        "failover_chain",
        "allowed_tools",
        "budget_cap_usd",
        "budget_cap_calls_per_hour",
        "sensitivity",
        "hold_guards",
    }
)
_OPTIONAL_KEYS = frozenset({"privacy_gate_approved"})
_ALLOWED_KEYS = _REQUIRED_KEYS | _OPTIONAL_KEYS


class RoleManifestError(ValueError):
    """A role manifest violates the fail-closed schema contract."""


class BudgetThrottleError(RoleManifestError):
    """Hourly-call or USD budget throttle rejects routing."""


class FailoverExhaustedError(RoleManifestError):
    """Every provider in the failover chain is unhealthy."""


class Sensitivity(StrEnum):
    INTERNAL = "INTERNAL"
    SENSITIVE = "SENSITIVE"


def _finite_float(name: str, value: int | float) -> float:
    try:
        converted = float(value)
    except OverflowError as exc:
        raise RoleManifestError(f"{name} must be a finite number") from exc
    if not math.isfinite(converted):
        raise RoleManifestError(f"{name} must be finite")
    return converted


def _require_str_tuple(name: str, value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise RoleManifestError(f"{name} must be a tuple of strings")
    items = tuple(value)
    if not items or any(not isinstance(v, str) or not v.strip() for v in items):
        raise RoleManifestError(f"{name} must contain only non-empty strings")
    if len(set(items)) != len(items):
        raise RoleManifestError(f"{name} must not contain duplicates")
    return items


def _validate_fields(m: RoleManifest) -> None:
    if not isinstance(m.role_id, str) or not _ROLE_ID_RE.match(m.role_id):
        raise RoleManifestError(f"invalid role_id: {m.role_id!r}")
    if m.role_id == "linus" and not m.allow_deferred_linus:
        raise RoleManifestError("linus (#3702) is deferred; requires explicit owner lift")
    _require_str_tuple("scope", m.scope)
    if not isinstance(m.cron, str):
        raise RoleManifestError("cron must be a string")
    tokens = m.cron.split()
    if len(tokens) != 5 or any(not _CRON_TOKEN_RE.match(t) for t in tokens) or m.cron != " ".join(tokens):
        raise RoleManifestError(f"cron must use canonical 5-field syntax: {m.cron!r}")
    if not isinstance(m.reports_to, str) or not m.reports_to.strip():
        raise RoleManifestError("reports_to must be a non-empty string")
    chain = _require_str_tuple("failover_chain", m.failover_chain)
    if any(p not in APPROVED_PROVIDERS for p in chain):
        raise RoleManifestError(f"failover_chain contains unapproved provider: {chain!r}")
    allowed_tools = _require_str_tuple("allowed_tools", m.allowed_tools)
    if isinstance(m.budget_cap_usd, bool) or not isinstance(m.budget_cap_usd, (int, float)):
        raise RoleManifestError("budget_cap_usd must be a finite number")
    budget_usd = _finite_float("budget_cap_usd", m.budget_cap_usd)
    if not 0.0 <= budget_usd <= MAX_BUDGET_CAP_USD:
        raise RoleManifestError("budget_cap_usd must be within [0.0, 50.0]")
    if isinstance(m.budget_cap_calls_per_hour, bool) or not isinstance(m.budget_cap_calls_per_hour, int):
        raise RoleManifestError("budget_cap_calls_per_hour must be a strict int")
    if m.budget_cap_calls_per_hour <= 0:
        raise RoleManifestError("budget_cap_calls_per_hour must be > 0")
    if not isinstance(m.sensitivity, Sensitivity):
        raise RoleManifestError("sensitivity must be INTERNAL or SENSITIVE")
    if not isinstance(m.privacy_gate_approved, bool):
        raise RoleManifestError("privacy_gate_approved must be a strict bool")
    if m.sensitivity is Sensitivity.SENSITIVE:
        if m.privacy_gate_approved is not True:
            raise RoleManifestError("SENSITIVE requires privacy_gate_approved=true")
        if "privacy_redaction_filter" not in allowed_tools:
            raise RoleManifestError("SENSITIVE requires privacy_redaction_filter in allowed_tools")
    if isinstance(m.hold_guards, (str, bytes)) or not isinstance(m.hold_guards, (frozenset, set, tuple, list)):
        raise RoleManifestError("hold_guards must be a set of strings")
    items = tuple(m.hold_guards)
    if not items or any(not isinstance(g, str) or not g for g in items):
        raise RoleManifestError("hold_guards must contain only non-empty strings")
    guards = frozenset(items)
        raise RoleManifestError("hold_guards must contain only non-empty strings")
    guards = frozenset(items)
    if not REQUIRED_HOLD_GUARDS.issubset(guards):
        raise RoleManifestError("hold_guards must preserve all standing holds")


@dataclass(frozen=True)
class RoleManifest:
    role_id: str
    scope: tuple[str, ...]
    cron: str
    reports_to: str
    failover_chain: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    budget_cap_usd: float
    budget_cap_calls_per_hour: int
    sensitivity: Sensitivity
    privacy_gate_approved: bool
    hold_guards: frozenset[str]
    allow_deferred_linus: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.allow_deferred_linus, bool):
            raise RoleManifestError("allow_deferred_linus must be a strict bool")
        _validate_fields(self)
        object.__setattr__(self, "scope", _require_str_tuple("scope", self.scope))
        object.__setattr__(self, "failover_chain", _require_str_tuple("failover_chain", self.failover_chain))
        object.__setattr__(self, "allowed_tools", _require_str_tuple("allowed_tools", self.allowed_tools))
        object.__setattr__(self, "budget_cap_usd", float(self.budget_cap_usd))
        object.__setattr__(self, "hold_guards", frozenset(self.hold_guards))


def _str_tuple_from_yaml(name: str, value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, list):
        raise RoleManifestError(f"{name} must be a YAML list of strings")
    return _require_str_tuple(name, value)


def parse_role_manifest(raw_yaml: str, *, allow_deferred_linus: bool = False) -> RoleManifest:
    """Parse and validate a YAML role manifest, failing closed on any violation."""
    if not isinstance(raw_yaml, str) or not isinstance(allow_deferred_linus, bool):
        raise RoleManifestError("raw_yaml must be str and allow_deferred_linus strict bool")
    try:
        data = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        raise RoleManifestError(f"malformed YAML: {exc}") from exc
    except ValueError as exc:
        # PyYAML's int constructor leaks a raw ValueError for literals over
        # sys.int_max_str_digits (4300); keep the contract fail-closed.
        raise RoleManifestError(f"malformed YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise RoleManifestError("manifest root must be a mapping")
    keys = set(data)
    if any(not isinstance(key, str) for key in keys):
        raise RoleManifestError("manifest keys must be strings")
    if not _REQUIRED_KEYS.issubset(keys):
        raise RoleManifestError(f"missing required keys: {sorted(_REQUIRED_KEYS - keys)}")
    if not keys.issubset(_ALLOWED_KEYS):
        raise RoleManifestError(f"unknown extra keys: {sorted(keys - _ALLOWED_KEYS)}")
    try:
        sensitivity = Sensitivity(data["sensitivity"])
    except (ValueError, TypeError) as exc:
        raise RoleManifestError(f"invalid sensitivity: {data['sensitivity']!r}") from exc
    guards_raw = data["hold_guards"]
    if isinstance(guards_raw, (str, bytes)) or not isinstance(guards_raw, list):
        raise RoleManifestError("hold_guards must be a YAML list of strings")
    if any(not isinstance(g, str) for g in guards_raw):
        raise RoleManifestError("hold_guards must contain only strings")
    return RoleManifest(
        role_id=data["role_id"],
        scope=_str_tuple_from_yaml("scope", data["scope"]),
        cron=data["cron"],
        reports_to=data["reports_to"],
        failover_chain=_str_tuple_from_yaml("failover_chain", data["failover_chain"]),
        allowed_tools=_str_tuple_from_yaml("allowed_tools", data["allowed_tools"]),
        budget_cap_usd=data["budget_cap_usd"],
        budget_cap_calls_per_hour=data["budget_cap_calls_per_hour"],
        sensitivity=sensitivity,
        privacy_gate_approved=data.get("privacy_gate_approved", False),
        hold_guards=frozenset(guards_raw),
        allow_deferred_linus=allow_deferred_linus,
    )


def select_routed_provider(
    manifest: RoleManifest,
    *,
    unhealthy_providers: AbstractSet[str],
    calls_last_hour: int,
    spend_usd_today: float = 0.0,
) -> str:
    """Return first healthy failover provider, throttling fail-closed."""
    if not isinstance(manifest, RoleManifest):
        raise RoleManifestError("manifest must be a RoleManifest")
    if isinstance(calls_last_hour, bool) or not isinstance(calls_last_hour, int):
        raise RoleManifestError("calls_last_hour must be a strict int")
    if calls_last_hour < 0:
        raise RoleManifestError("calls_last_hour must be >= 0")
    if isinstance(unhealthy_providers, (str, bytes)) or not isinstance(unhealthy_providers, AbstractSet):
        raise RoleManifestError("unhealthy_providers must be a set of strings")
    if any(not isinstance(p, str) for p in unhealthy_providers):
        raise RoleManifestError("unhealthy_providers must contain only strings")
    if isinstance(spend_usd_today, bool) or not isinstance(spend_usd_today, (int, float)):
        raise RoleManifestError("spend_usd_today must be a finite number")
    spend_usd = _finite_float("spend_usd_today", spend_usd_today)
    if spend_usd < 0.0:
        raise RoleManifestError("spend_usd_today must be finite and >= 0")
    if calls_last_hour >= manifest.budget_cap_calls_per_hour:
        raise BudgetThrottleError("hourly call cap reached")
    if spend_usd > manifest.budget_cap_usd:
        raise BudgetThrottleError("USD budget cap exceeded (zero-paygo when cap is 0.0)")
    unhealthy = set(unhealthy_providers)
    for provider in manifest.failover_chain:
        if provider not in unhealthy:
            return provider
    raise FailoverExhaustedError("all failover providers are unhealthy")
