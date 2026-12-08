"""SubQ prepaid OpenAI-compatible provider (issue #4991).

SubQ is reached through the Codex CLI's OpenAI-compatible transport
(``OPENAI_BASE_URL`` / ``OPENAI_API_KEY``); the credential and endpoint are
operator-supplied so no endpoint is hard-coded in the repository.
"""

from __future__ import annotations

import pytest
from agent_remediation import provider_registry

from staff import adapters, subq_provider

pytestmark = pytest.mark.unit

_BASE = "https://subq.example.invalid/v1"
_KEY = "subq-test-key"


def _configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUBQ_API_KEY", _KEY)
    monkeypatch.setenv("SUBQ_BASE_URL", _BASE)
    monkeypatch.delenv("SUBQ_MODEL", raising=False)


def test_environment_requires_key_and_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUBQ_API_KEY", raising=False)
    monkeypatch.delenv("SUBQ_BASE_URL", raising=False)
    with pytest.raises(subq_provider.SubQNotConfigured):
        subq_provider.subq_environment()

    monkeypatch.setenv("SUBQ_API_KEY", _KEY)
    with pytest.raises(subq_provider.SubQNotConfigured):
        subq_provider.subq_environment()


def test_environment_maps_openai_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    _configured(monkeypatch)
    env = subq_provider.subq_environment()
    assert env == {
        "OPENAI_API_KEY": _KEY,
        "OPENAI_BASE_URL": _BASE,
        "OPENAI_MODEL": subq_provider.SUBQ_DEFAULT_MODEL,
    }
    monkeypatch.setenv("SUBQ_MODEL", "subq-custom-7")
    assert subq_provider.subq_environment()["OPENAI_MODEL"] == "subq-custom-7"


def test_availability_needs_credentials_and_codex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUBQ_API_KEY", raising=False)
    monkeypatch.delenv("SUBQ_BASE_URL", raising=False)
    assert subq_provider.subq_available() is False

    _configured(monkeypatch)
    monkeypatch.setattr(subq_provider.shutil, "which", lambda name, path=None: None)
    assert subq_provider.subq_available() is False
    monkeypatch.setattr(subq_provider.shutil, "which", lambda name, path=None: "/usr/local/bin/codex")
    assert subq_provider.subq_available() is True


def test_adapter_uses_codex_openai_transport() -> None:
    adapter = adapters.get_adapter("subq")
    assert adapter.executable == "codex"
    assert adapter.default_model == subq_provider.SUBQ_DEFAULT_MODEL
    assert adapter.env_builder is subq_provider.subq_environment
    assert adapter.installed_override is subq_provider.subq_available
    assert "{model}" in adapter.argv and "{prompt}" in adapter.argv


def test_registry_resolves_subq_spellings() -> None:
    assert provider_registry.canonical_provider_id("subq") == "subq_api"
    assert provider_registry.canonical_provider_id("subq-api") == "subq_api"
    entry = provider_registry.by_dashboard_id()["subq_api"]
    assert entry.auth_mode == "api_key"
    assert "SUBQ_API_KEY" in entry.required_env
    assert "SUBQ_BASE_URL" in entry.required_env


def test_billing_kind_is_prepaid() -> None:
    from staff import quota

    assert quota.billing("subq") == "prepaid"
    assert quota.billing("subq_api") == "prepaid"
    assert quota.billing("subq-api") == "prepaid"


def test_spec_is_registered() -> None:
    from staff.provider_spec import staff_provider_ids

    assert "subq" in staff_provider_ids()
