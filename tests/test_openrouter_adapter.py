"""Fail-closed OpenRouter CLI adapter contract (issue #5083).

The adapter is narrow by design: it only *builds* an argv for the local
``openrouter`` CLI. It refuses (fails closed) unless the provider is
explicitly enabled, an API key is present, and the binary resolves. It never
executes anything itself.
"""

from __future__ import annotations

import pytest
from agent_remediation.provider_registry import PROVIDER_REGISTRY
from openrouter_adapter import OpenRouterRefusal, build_openrouter_argv


def _entry() -> object:
    for entry in PROVIDER_REGISTRY:
        if entry.dashboard_id == "openrouter_cli":
            return entry
    raise AssertionError("openrouter_cli registry entry missing")


def test_registry_entry_ships_inert_and_fail_closed() -> None:
    entry = _entry()
    assert entry.conductor_id == "openrouter-cli"  # type: ignore[attr-defined]
    assert entry.enabled is False  # type: ignore[attr-defined]
    assert entry.required_env == ("OPENROUTER_API_KEY",)  # type: ignore[attr-defined]
    assert entry.availability_probe == ("openrouter",)  # type: ignore[attr-defined]
    assert entry.cloud_mutation_allowed is False  # type: ignore[attr-defined]
    assert entry.private_ok is False  # type: ignore[attr-defined]
    assert entry.capabilities == ("code_review",)  # type: ignore[attr-defined]


def test_build_argv_happy_path() -> None:
    argv = build_openrouter_argv(
        "review this diff",
        model="openai/gpt-5",
        enabled=True,
        api_key_present=True,
        binary_path="/usr/local/bin/openrouter",
    )
    assert argv == ["/usr/local/bin/openrouter", "run", "--model", "openai/gpt-5", "review this diff"]


def test_build_argv_without_model() -> None:
    argv = build_openrouter_argv(
        "review",
        enabled=True,
        api_key_present=True,
        binary_path="openrouter",
    )
    assert argv == ["openrouter", "run", "review"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"enabled": False, "api_key_present": True, "binary_path": "openrouter"},
        {"enabled": True, "api_key_present": False, "binary_path": "openrouter"},
        {"enabled": True, "api_key_present": True, "binary_path": None},
        {"enabled": True, "api_key_present": True, "binary_path": "  "},
    ],
)
def test_refuses_when_not_ready(kwargs: dict[str, object]) -> None:
    with pytest.raises(OpenRouterRefusal):
        build_openrouter_argv("review", **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("model", ["", "  ", "has space", "semi;colon", "dollar$sign", "--flag-inject"])
def test_refuses_bad_model(model: str) -> None:
    with pytest.raises(OpenRouterRefusal):
        build_openrouter_argv(
            "review",
            model=model,
            enabled=True,
            api_key_present=True,
            binary_path="openrouter",
        )


@pytest.mark.parametrize(
    "prompt",
    ["", "   ", "x" * 200_001],
    ids=["empty", "blank", "oversized"],
)
def test_refuses_bad_prompt(prompt: str) -> None:
    with pytest.raises(OpenRouterRefusal):
        build_openrouter_argv(
            prompt,
            enabled=True,
            api_key_present=True,
            binary_path="openrouter",
        )
