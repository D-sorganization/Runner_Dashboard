"""WP1 (#5036): versioned provider registry schema contract tests.

Covers model IDs, RPM caps, off-peak windows, wall-time/turn floors, and the
schema-locked privacy tags (``logs_prompts``, ``trains_on_prompts``,
``private_ok``). ``private_ok=false`` is locked for the NVIDIA NIM free tier
and Meta Muse Contributor Mode, and validation must reject any provider that
logs or trains on prompts while claiming ``private_ok=true``.
"""

from __future__ import annotations

import dataclasses
import os
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

os.environ.setdefault("DASHBOARD_API_KEY", "test-key")


def _entry(provider_id: str):
    from agent_remediation.provider_registry import by_dashboard_id  # noqa: PLC0415

    return by_dashboard_id()[provider_id]


def _bare_entry(**overrides):
    from agent_remediation.provider_registry import ProviderEntry  # noqa: PLC0415

    fields = {
        "dashboard_id": "x_provider",
        "conductor_id": "x-provider",
        "label": "X",
        "execution_mode": "remote_session",
        "dispatch_mode": "future",
        "auth_mode": "api_key",
        "resource": "runner",
        "capabilities": ("code_edit",),
        "cost_per_task": 0.0,
        "max_concurrency": 1,
    }
    fields.update(overrides)
    return ProviderEntry(**fields)


class TestVersionedSchemaFields:
    def test_schema_version_constant(self) -> None:
        from agent_remediation.provider_registry import PROVIDER_REGISTRY_SCHEMA_VERSION  # noqa: PLC0415

        assert PROVIDER_REGISTRY_SCHEMA_VERSION == "1.1.0"

    def test_every_entry_declares_schema_fields(self) -> None:
        from agent_remediation.provider_registry import PROVIDER_REGISTRY  # noqa: PLC0415

        for entry in PROVIDER_REGISTRY:
            assert entry.rpm_cap is None or (isinstance(entry.rpm_cap, int) and entry.rpm_cap >= 1), entry.dashboard_id
            for window in entry.off_peak_windows:
                start, end = window
                assert 0 <= start < end <= 24, (entry.dashboard_id, window)
            assert entry.min_wall_time_seconds >= 0, entry.dashboard_id
            assert entry.min_turns >= 0, entry.dashboard_id
            assert isinstance(entry.logs_prompts, bool), entry.dashboard_id
            assert isinstance(entry.trains_on_prompts, bool), entry.dashboard_id
            assert isinstance(entry.private_ok, bool), entry.dashboard_id
            assert all(isinstance(m, str) and m for m in entry.embedding_models), entry.dashboard_id

    def test_new_providers_declare_caps_windows_and_floors(self) -> None:
        for provider_id in ("nvidia_nim_api", "meta_muse_contributor"):
            entry = _entry(provider_id)
            assert entry.models, provider_id
            assert entry.rpm_cap is not None and entry.rpm_cap >= 1, provider_id
            assert entry.off_peak_windows, provider_id
            assert entry.min_wall_time_seconds >= 1, provider_id
            assert entry.min_turns >= 1, provider_id


class TestPrivacyLock:
    def test_nvidia_nim_free_tier_private_ok_locked_false(self) -> None:
        entry = _entry("nvidia_nim_api")
        assert entry.logs_prompts is True
        assert entry.trains_on_prompts is True
        assert entry.private_ok is False

    def test_meta_muse_contributor_private_ok_locked_false(self) -> None:
        entry = _entry("meta_muse_contributor")
        assert entry.logs_prompts is True
        assert entry.trains_on_prompts is True
        assert entry.private_ok is False

    def test_no_logging_or_training_provider_claims_private_ok(self) -> None:
        from agent_remediation.provider_registry import PROVIDER_REGISTRY  # noqa: PLC0415

        offenders = [
            e.dashboard_id for e in PROVIDER_REGISTRY if e.private_ok and (e.logs_prompts or e.trains_on_prompts)
        ]
        assert offenders == []

    def test_locked_ids_constant_covers_nvidia_and_muse(self) -> None:
        from agent_remediation.provider_registry import PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS  # noqa: PLC0415

        assert "nvidia_nim_api" in PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS
        assert "meta_muse_contributor" in PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS

    def test_validate_rejects_flipped_private_ok_on_logging_provider(self) -> None:
        from agent_remediation.provider_registry import validate_registry  # noqa: PLC0415

        bad = _bare_entry(logs_prompts=True, trains_on_prompts=False, private_ok=True)
        with pytest.raises(AssertionError, match="private_ok"):
            validate_registry((bad,))

    def test_validate_rejects_flipped_private_ok_on_training_provider(self) -> None:
        from agent_remediation.provider_registry import validate_registry  # noqa: PLC0415

        bad = _bare_entry(logs_prompts=False, trains_on_prompts=True, private_ok=True)
        with pytest.raises(AssertionError, match="private_ok"):
            validate_registry((bad,))

    def test_validate_rejects_locked_provider_with_private_ok_true(self) -> None:
        from agent_remediation.provider_registry import validate_registry  # noqa: PLC0415

        bad = _bare_entry(
            dashboard_id="nvidia_nim_api",
            conductor_id="nvidia-nim-api",
            logs_prompts=False,
            trains_on_prompts=False,
            private_ok=True,
        )
        with pytest.raises(AssertionError, match="private_ok"):
            validate_registry((bad,))

    def test_validate_rejects_bad_caps_windows_and_floors(self) -> None:
        from agent_remediation.provider_registry import validate_registry  # noqa: PLC0415

        with pytest.raises(AssertionError, match="rpm_cap"):
            validate_registry((_bare_entry(rpm_cap=0),))
        with pytest.raises(AssertionError, match="off_peak"):
            validate_registry((_bare_entry(off_peak_windows=((6, 6),)),))
        with pytest.raises(AssertionError, match="min_wall_time_seconds"):
            validate_registry((_bare_entry(min_wall_time_seconds=-1),))
        with pytest.raises(AssertionError, match="min_turns"):
            validate_registry((_bare_entry(min_turns=-1),))

    def test_private_ok_for_unknown_provider_fails_closed(self) -> None:
        from agent_remediation.provider_registry import private_ok_for  # noqa: PLC0415

        assert private_ok_for("ollama") is True
        assert private_ok_for("nvidia_nim_api") is False
        assert private_ok_for("meta_muse_contributor") is False
        assert private_ok_for("no_such_provider") is False


class TestOllamaEmbeddingEntry:
    def test_ollama_declares_local_embedding_models(self) -> None:
        entry = _entry("ollama")
        assert entry.embedding_models == ("nomic-embed-text", "bge-m3")
        assert entry.private_ok is True
        assert entry.logs_prompts is False
        assert entry.trains_on_prompts is False

    def test_embedding_models_constant(self) -> None:
        from agent_remediation.provider_registry import LOCAL_OLLAMA_EMBEDDING_MODELS  # noqa: PLC0415

        assert LOCAL_OLLAMA_EMBEDDING_MODELS == ("nomic-embed-text", "bge-m3")

    def test_library_embedder_default_model_matches_registry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from library.embeddings import embed_model  # noqa: PLC0415

        monkeypatch.delenv("LIBRARY_EMBED_MODEL", raising=False)
        assert embed_model() == "nomic-embed-text"


class TestNewProvidersShipInert:
    def test_nvidia_and_muse_are_listed_but_not_enabled(self) -> None:
        for provider_id in ("nvidia_nim_api", "meta_muse_contributor"):
            entry = _entry(provider_id)
            assert entry.enabled is False, provider_id
            assert entry.dispatch_mode == "future", provider_id
            assert entry.models, provider_id


class TestMuseAliasCoexistence:
    """Merge invariant from #5033 x #5036: ``muse`` resolves to ``muse_cli``.

    Both PRs added a ``"muse"`` key to ``PROVIDER_ID_COMPATIBILITY``; a silent
    dict-key collision would re-route the Muse Code CLI lane to the inert
    Meta Muse Contributor row and break ``test_muse_launcher_5033``.
    """

    def test_muse_alias_resolves_to_muse_cli(self) -> None:
        from agent_remediation.provider_registry import canonical_provider_id  # noqa: PLC0415

        assert canonical_provider_id("muse") == "muse_cli"
        assert canonical_provider_id("muse-cli") == "muse_cli"

    def test_meta_muse_aliases_resolve_to_meta_muse_contributor(self) -> None:
        from agent_remediation.provider_registry import canonical_provider_id  # noqa: PLC0415

        assert canonical_provider_id("meta-muse") == "meta_muse_contributor"
        assert canonical_provider_id("meta-muse-contributor") == "meta_muse_contributor"


class TestRegistryPayloadExposesSchema:
    def test_build_registry_payload_includes_schema_fields(self) -> None:
        from routers.providers import build_registry  # noqa: PLC0415

        payload = build_registry(ollama_models_fetcher=lambda _url: [])
        assert payload["schema_version"] == "1.1.0"
        by_id = {p["dashboard_id"]: p for p in payload["providers"]}
        nvidia = by_id["nvidia_nim_api"]
        assert nvidia["private_ok"] is False
        assert nvidia["logs_prompts"] is True
        assert nvidia["trains_on_prompts"] is True
        assert nvidia["rpm_cap"] >= 1
        assert nvidia["off_peak_windows"]
        assert nvidia["min_wall_time_seconds"] >= 1
        assert nvidia["min_turns"] >= 1
        ollama = by_id["ollama"]
        assert ollama["embedding_models"] == ["nomic-embed-text", "bge-m3"]
        assert ollama["private_ok"] is True


def test_entry_is_frozen_schema_record() -> None:
    entry = _entry("ollama")
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.private_ok = True  # type: ignore[misc]
