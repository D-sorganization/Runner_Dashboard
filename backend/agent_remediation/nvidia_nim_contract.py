"""Fail-closed NVIDIA NIM provider-contract fixture validator (#5044).

Pure validation of the mock contract fixture: an inert, public-only NIM
row must never be flipped to enabled, private-ok, or secret-bearing by a
tampered fixture. Any deviation raises ``ValueError`` (fail closed).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from agent_remediation.provider_registry import (
    PROVIDER_REGISTRY_SCHEMA_VERSION,
    by_dashboard_id,
)

_SECRET_RE = re.compile(r"nvapi-[A-Za-z0-9_-]{8,}")

_REQUIRED_KEYS = frozenset(
    {
        "schema_version",
        "dashboard_id",
        "conductor_id",
        "label",
        "execution_mode",
        "dispatch_mode",
        "auth_mode",
        "resource",
        "capabilities",
        "cost_per_task",
        "max_concurrency",
        "models",
        "required_env",
        "setup_hint",
        "enabled",
        "cloud_mutation_allowed",
        "remote",
        "editable",
        "experimental",
        "rpm_cap",
        "off_peak_windows",
        "min_wall_time_seconds",
        "min_turns",
        "logs_prompts",
        "trains_on_prompts",
        "private_ok",
    }
)


def nim_contract_from_registry() -> dict[str, Any]:
    """Project the live NIM registry row onto the pinned contract shape."""
    e = by_dashboard_id()["nvidia_nim_api"]
    return {
        "schema_version": PROVIDER_REGISTRY_SCHEMA_VERSION,
        "dashboard_id": e.dashboard_id,
        "conductor_id": e.conductor_id,
        "label": e.label,
        "execution_mode": e.execution_mode,
        "dispatch_mode": e.dispatch_mode,
        "auth_mode": e.auth_mode,
        "resource": e.resource,
        "capabilities": sorted(e.capabilities),
        "cost_per_task": float(e.cost_per_task),
        "max_concurrency": int(e.max_concurrency),
        "models": sorted(e.models),
        "required_env": list(e.required_env),
        "setup_hint": e.setup_hint,
        "enabled": e.enabled,
        "cloud_mutation_allowed": e.cloud_mutation_allowed,
        "remote": e.remote,
        "editable": e.editable,
        "experimental": e.experimental,
        "rpm_cap": e.rpm_cap,
        "off_peak_windows": [list(w) for w in e.off_peak_windows],
        "min_wall_time_seconds": e.min_wall_time_seconds,
        "min_turns": e.min_turns,
        "logs_prompts": e.logs_prompts,
        "trains_on_prompts": e.trains_on_prompts,
        "private_ok": e.private_ok,
    }


def _reject_secret(value: object, key: str) -> None:
    if isinstance(value, str) and _SECRET_RE.search(value):
        raise ValueError(f"nvidia_nim_contract: secret-looking value in {key!r}")
    if isinstance(value, list):
        for item in value:
            _reject_secret(item, key)


def validate_nim_contract(payload: object) -> dict[str, Any]:
    """Return a copy of ``payload`` or raise ``ValueError`` (fail closed)."""
    if not isinstance(payload, dict):
        raise ValueError("nvidia_nim_contract: payload must be an object")
    keys = frozenset(payload)
    if keys != _REQUIRED_KEYS:
        raise ValueError(
            f"nvidia_nim_contract: key mismatch missing={sorted(_REQUIRED_KEYS - keys)} "
            f"extra={sorted(keys - _REQUIRED_KEYS)}"
        )
    for key, value in payload.items():
        _reject_secret(value, key)
    if payload["schema_version"] != PROVIDER_REGISTRY_SCHEMA_VERSION:
        raise ValueError("nvidia_nim_contract: schema_version mismatch")
    if payload["dashboard_id"] != "nvidia_nim_api" or payload["conductor_id"] != "nvidia-nim-api":
        raise ValueError("nvidia_nim_contract: provider id mismatch")
    if payload["enabled"] is not False or payload["cloud_mutation_allowed"] is not False:
        raise ValueError("nvidia_nim_contract: NIM must stay inert and non-mutating")
    if payload["dispatch_mode"] != "future" or payload["auth_mode"] != "api_key":
        raise ValueError("nvidia_nim_contract: dispatch/auth mode mismatch")
    if payload["private_ok"] is not False:
        raise ValueError("nvidia_nim_contract: private_ok must be False (free tier logs/trains)")
    if payload["logs_prompts"] is not True or payload["trains_on_prompts"] is not True:
        raise ValueError("nvidia_nim_contract: logs_prompts/trains_on_prompts must be True")
    if payload["required_env"] != ["NVIDIA_API_KEY"]:
        raise ValueError("nvidia_nim_contract: required_env mismatch")
    models = payload["models"]
    if (
        not isinstance(models, list)
        or not models
        or not all(isinstance(m, str) and m for m in models)
        or len(models) != len(set(models))
    ):
        raise ValueError("nvidia_nim_contract: models must be unique non-empty strings")
    rpm = payload["rpm_cap"]
    if isinstance(rpm, bool) or not isinstance(rpm, int) or rpm < 1:
        raise ValueError("nvidia_nim_contract: rpm_cap must be an int >= 1")
    windows = payload["off_peak_windows"]
    if not isinstance(windows, list) or not windows:
        raise ValueError("nvidia_nim_contract: off_peak_windows must be non-empty")
    for w in windows:
        if (
            not isinstance(w, list)
            or len(w) != 2
            or any(isinstance(x, bool) or not isinstance(x, int) for x in w)
            or not (0 <= w[0] < w[1] <= 24)
        ):
            raise ValueError("nvidia_nim_contract: bad off_peak window")
    for floor in ("min_wall_time_seconds", "min_turns"):
        v = payload[floor]
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise ValueError(f"nvidia_nim_contract: {floor} must be an int >= 1")
    return dict(payload)


def load_nim_contract_fixture(path: Path) -> dict[str, Any]:
    """Load and validate a NIM contract fixture; fail closed on any error."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"nvidia_nim_contract: cannot read fixture: {exc}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"nvidia_nim_contract: malformed JSON: {exc}") from exc
    return validate_nim_contract(payload)
