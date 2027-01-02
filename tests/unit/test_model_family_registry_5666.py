"""Issue 5666: golden tables and decisions captured before the one registry existed."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest
from coordination import merge_shepherd_exact_head as shepherd

from shared_scripts import independent_exact_head_review as guard
from staff import model_family_registry as backend_registry
from staff import review as staff_review

pytestmark = pytest.mark.unit

REGISTRY_FILE = Path(__file__).resolve().parents[2] / "config" / "model_family_registry.toml"


def _pairs(blob: str) -> dict[str, str]:
    return {pair.split(":", 1)[0]: pair.split(":", 1)[1] for pair in blob.split()}


def _rows(blob: str) -> list[tuple[str, ...]]:
    return [tuple(cell.strip() for cell in line.split("|")) for line in blob.strip().splitlines()]


GOLDEN_PROVIDER_FAMILY = _pairs(
    "claude:anthropic claude-ollama:anthropic anthropic-api:anthropic codex:openai gemini:google "
    "antigravity:google cursor-agent:cursor ollama:local qwen:alibaba grok:xai grok-chat:xai"
)
GOLDEN_MODEL_HINTS = _pairs(
    "claude:anthropic opus:anthropic haiku:anthropic sonnet:anthropic gpt:openai codex:openai o3:openai "
    "o4:openai gemini:google neon:google grok:xai qwen:alibaba muse:muse"
)
GOLDEN_AUTHOR_TOKENS = _pairs(
    "claude:anthropic anthropic:anthropic opus:anthropic sonnet:anthropic haiku:anthropic codex:openai "
    "gpt:openai openai:openai gemini:google agy:google antigravity:google google:google cursor:cursor "
    "composer:cursor qwen:alibaba alibaba:alibaba grok:xai xai:xai deepseek:deepseek glm:zhipu zhipu:zhipu muse:muse"
)
GOLDEN_IDENTITY_TOKENS = _pairs(
    "claude:anthropic anthropic:anthropic codex:openai gpt:openai openai:openai gemini:google agy:google "
    "antigravity:google google:google cursor:cursor qwen:alibaba alibaba:alibaba grok:xai xai:xai deepseek:deepseek "
    "muse:muse"
)
_PREFIX_GROUPS = (
    "anthropic:claude-,anthropic openai:gpt-,o1-,o3-,o4-,codex-,openai google:gemini-,gemma-,google "
    "xai:grok-,x-ai,xai alibaba:qwen,alibaba deepseek:deepseek moonshot:kimi-,moonshot zhipu:glm-,z-ai,zhipu "
    "nvidia:nemotron,nvidia meta:llama-,meta-llama mistral:mistral,mixtral,codestral muse:muse-"
)
GOLDEN_MODEL_PREFIXES = tuple(
    (tuple(p.split(",")), fam) for fam, p in (g.split(":", 1) for g in _PREFIX_GROUPS.split())
)

ACME: dict[str, Any] = tomllib.loads(
    'family = "acme"\nproviders = ["acme-cli"]\nprovider_alias = true\nmodel_prefixes = ["acme-"]\n'
    'model_hints = ["acme"]\nauthor_tokens = ["acme"]\nidentity_tokens = ["acme"]'
)
ACME_TOML = (
    'schema_version = 1\nfamilies = [\n  {family = "acme", providers = ["acme-cli"], provider_alias = true, '
    'model_prefixes = ["acme-"], model_hints = ["acme"], author_tokens = ["acme"], identity_tokens = ["acme"]},\n]\n'
)

STAFF_CASES = """
claude | | anthropic
cursor-agent | gpt-6.1-sol | openai
grok | muse/claude-opus-5-6 | anthropic
| unknown-model-x |
"""
GUARD_CASES = """
agy-desk-001 | google
qwen-og-rd-4804 | alibaba
glm-5.3-flash:cloud | zhipu
muse-ember-1.1 | muse
o3-mini |
"""
MODEL_CASES = """
claude-opus-5-6 | anthropic
gpt-6.1-sol | openai
agy/gemini-4-neon-high | google
muse/claude-opus-5-6 |
glm-5.3-flash:cloud | zhipu
qwen/qwen3.8-flash | alibaba
claude-ollama/glm-5.3-flash:cloud |
"""
PROVIDER_CASES = """
claude | anthropic
codex | openai
muse | muse
deepseek | deepseek
fleet | fleet
ollama | local
zhipu |
|
"""
IDENTITY_CASES = """
| claude-opus-5-6 | anthropic
d-sorggeneralagent[bot] | muse/muse-ember-1.1 | muse
| agy | google
d-sorgcodexagent[bot] | claude-opus-5-6 | anthropic,openai
"""
ACTOR_CASES = """
muse | muse-ember-1.1 | | muse
claude | muse-ember-1.1 | |
fleet | claude-opus-5-6 | d-sorggeneralagent[bot] | anthropic
| | d-sorgclaudeagent[bot] | anthropic
cursor-agent | | |
"""


@pytest.fixture
def acme_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A synthetic registry naming only the ``acme`` vendor every consumer must resolve live."""
    path = tmp_path / "model_family_registry.toml"
    path.write_text(ACME_TOML, encoding="utf-8")
    monkeypatch.setattr(backend_registry, "REGISTRY_PATH", path)
    monkeypatch.setattr(guard, "_REGISTRY_PATH", path)
    return path


def test_registry_file_loads_and_both_readers_agree() -> None:
    assert backend_registry.author_token_map() == guard._author_token_table(guard._REGISTRY_PATH)
    assert backend_registry.author_token_map() == GOLDEN_AUTHOR_TOKENS
    assert backend_registry.provider_family_map() == GOLDEN_PROVIDER_FAMILY
    assert backend_registry.model_hint_pairs() == tuple(GOLDEN_MODEL_HINTS.items())
    assert backend_registry.model_prefix_pairs() == GOLDEN_MODEL_PREFIXES
    assert backend_registry.identity_token_map() == GOLDEN_IDENTITY_TOKENS


def test_consumer_decisions_unchanged() -> None:
    assert staff_review.PROVIDER_FAMILY == GOLDEN_PROVIDER_FAMILY
    for provider, model, family in _rows(STAFF_CASES):
        assert staff_review._resolved_family(provider, model) == family, (provider, model)
    for text, family in _rows(GUARD_CASES):
        assert guard.author_provider_family(text) == family, text
    for model, family in _rows(MODEL_CASES):
        assert shepherd._model_family(model) == family, model
    for provider, family in _rows(PROVIDER_CASES):
        assert shepherd._provider_family(provider) == family, provider
    for login, model, families in _rows(IDENTITY_CASES):
        assert shepherd._identity_families(login, model) == frozenset(f for f in families.split(",") if f), model
    for provider, model, login, family in _rows(ACTOR_CASES):
        assert shepherd.resolve_actor_family(provider, model, login) == family, (provider, model, login)


def test_all_three_consumers_read_the_registry_live(acme_registry: Path) -> None:
    assert staff_review._resolved_family("acme-cli", "") == "acme"
    assert staff_review._resolved_family("claude", "acme-pro-1") == "acme"
    assert guard.author_provider_family("acme-lane-1") == "acme"
    assert shepherd._model_family("acme-pro-1") == "acme"
    assert shepherd._provider_family("acme") == "acme"
    assert shepherd._identity_families("", "acme-pro-1") == frozenset({"acme"})


def _malformed_docs() -> list[Any]:
    """Backend-invalid decoded registry documents: one entry per defect class."""
    acme = dict(ACME)
    row_patches = (
        {"provider_alias": 1},
        {"author_tokens": [True]},
        {"model_hints": [float("nan")]},
        {"model_prefixes": [float("inf")]},
        {"providers": "claude"},
        {"identity_tokens": ["UPPER"]},
        {"extra": 1},
    )
    docs: list[Any] = [
        {"families": [acme]},
        {"schema_version": 1, "families": []},
        {"schema_version": 1, "families": "acme"},
    ]
    docs += [{"schema_version": v, "families": [acme]} for v in (True, 2, 0, 1.5, float("nan"), float("inf"))]
    docs += [
        {"schema_version": 1, "families": rows} for rows in ([acme, dict(acme)], [acme, {**acme, "family": "other"}])
    ]
    docs += [{"schema_version": 1, "families": [{**acme, **patch}]} for patch in row_patches]
    docs.append({"schema_version": 1, "families": [{k: v for k, v in acme.items() if k != "model_hints"}]})
    return docs


def test_missing_registry_raises_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing registry must raise rather than collapse to no families (#5667)."""
    absent = tmp_path / "absent.toml"
    with pytest.raises(FileNotFoundError):
        backend_registry.load_families(absent)
    with pytest.raises(FileNotFoundError):
        guard._author_token_table(absent)

    monkeypatch.setattr(backend_registry, "REGISTRY_PATH", absent)
    monkeypatch.setattr(guard, "_REGISTRY_PATH", absent)
    # Staff reviewer selection: same-family providers must not read as independent.
    with pytest.raises(FileNotFoundError):
        staff_review._resolved_family("cursor-agent", "claude-opus-5-6")
    with pytest.raises(FileNotFoundError):
        staff_review.select_reviewers_for_risk_tier(
            repo="D-sorganization/Runner_Dashboard",
            author_provider="claude",
            author_model="claude-opus-5-6",
            risk_req=1,
        )
    # Arm gate: a model-less PASS is judged by login family, so it must not
    # clear the gate (and must raise) when families are unreadable. A named
    # PASS no longer consults family at all (#5692), so it raises nothing here.
    row = guard.IndependentHeadReview(
        verdict="PASS",
        head_sha="a" * 40,
        reviewer_model="",
        created_at="2027-01-01T00:00:00Z",
        reviewer_login="d-sorgclaudeagent[bot]",
    )
    contributor = guard.PullContributor(login="d-sorggeneralagent[bot]", model="claude-opus-5-6")
    with pytest.raises(FileNotFoundError):
        guard.verdict_is_independent(row, "claude-opus-5-6", contributors=[contributor])
    with pytest.raises(FileNotFoundError):
        guard.reviewer_is_same_provider_lane("d-sorgclaudeagent[bot]", "claude-opus-5-6")


def test_malformed_registry_raises(tmp_path: Path) -> None:
    path = tmp_path / "syntax.toml"
    path.write_text("schema_version = 1\nfamilies = [\n", encoding="utf-8")
    with pytest.raises(ValueError):
        backend_registry.load_families(path)
    for doc in _malformed_docs():
        with pytest.raises(ValueError):
            backend_registry.parse_families(doc)
    guard_docs = (
        'schema_version = true\nfamilies = [{family = "acme", author_tokens = []}]\n',
        "schema_version = 1\nfamilies = []\n",
        'schema_version = 1\nfamilies = [{family = "acme", author_tokens = "acme"}]\n',
        'schema_version = 1\nfamilies = [{family = "acme", author_tokens = ["acme"]}, '
        '{family = "other", author_tokens = ["acme"]}]\n',
    )
    for index, text in enumerate(guard_docs):
        path = tmp_path / f"guard-{index}.toml"
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            guard._author_token_table(path)
