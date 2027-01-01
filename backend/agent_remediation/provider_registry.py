"""Canonical provider registry table — the ONE source of truth (issue #810).

Collapses three formerly duplicated lists (``agent_remediation.providers.PROVIDERS``,
the Conductor adapters' ``ProviderMeta``, and the remediation router's
``_PROVIDERS_WITH_MODEL_SELECTION`` set) into one list of :class:`ProviderEntry`
records. Each entry pairs the dashboard ``dashboard_id`` (underscore) with the
Conductor ``conductor_id`` (hyphen) and carries the *static* metadata shared by
both the dashboard UI and the Conductor orchestrator.

DRY: this table is the source; ``providers.py`` derives its ``PROVIDERS`` dict
and ``AgentProvider`` instances *from* this table. Design by Contract:
:func:`validate_registry` asserts the table's invariants at import time so a
malformed edit fails loudly. Law of Demeter: entries are flat, frozen
dataclasses; consumers read scalar fields and flat tuples directly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from conductor_constants import AUTH_KINDS, CAPABILITIES, RESOURCES


@dataclass(frozen=True, slots=True)
class ProviderEntry:
    """One row of the canonical provider table.

    Attributes:
        dashboard_id: Underscore id used by the dashboard (e.g. ``claude_code_cli``).
        conductor_id: Hyphen id used by the Conductor routing policy
            (e.g. ``claude-cli``).
        label: Human-readable provider label.
        execution_mode: Dashboard execution mode (e.g. ``local_exec``).
        dispatch_mode: Dashboard dispatch mode (e.g. ``github_actions``).
        auth_mode: One of :data:`conductor_constants.AUTH_KINDS`.
        resource: One of :data:`conductor_constants.RESOURCES`.
        capabilities: Conductor capabilities offered (subset of
            :data:`conductor_constants.CAPABILITIES`).
        cost_per_task: Baseline USD cost per task (>= 0).
        max_concurrency: Max in-flight tasks (>= 1).
        models: Curated static model list (CLI providers). Empty for providers
            with no model selection or whose models are fetched live.
        models_endpoint: Live-models endpoint URL, or ``None``.
        availability_probe: Binaries to probe for dashboard availability.
        required_env: Env vars required for dashboard availability.
        credential_id: Probe id in ``routers/credentials.py`` to derive
            login_status from (defaults to ``dashboard_id``).
        setup_hint: One-line setup guidance surfaced to the operator (#812).
        editable: Whether the provider is operator-editable.
        remote: Whether the provider runs a remote session.
        experimental: Whether the provider is gated/experimental.
        enabled: Whether the provider may be selected for dispatch (#1193).
            Retired providers stay in the table for back-compat (their ids,
            routes and history remain resolvable) but are never planned.
        cloud_mutation_allowed: Whether this provider's *cloud* dispatch path
            (``staff.cloud_dispatch``) may mutate — open PRs, push branches,
            trigger workflows. Defaults to ``True``; hard-gated to ``False``
            when the cloud lane cannot satisfy identity/ingress requirements
            (#4081: Cursor cloud agents, ADR-0007 — the fleet-gh wrapper is
            local-only, so a Cursor cloud session cannot authenticate as the
            fleet bot). Enforced at the dispatch boundary; independent of
            ``enabled``.
        notes: Free-form operator notes.
        rpm_cap: Declared requests-per-minute cap, or ``None`` when no cap is
            declared (subscription-managed or local). ``>= 1`` when set (#5036).
        off_peak_windows: Declared preferred off-peak windows as UTC
            ``(start_hour, end_hour)`` half-open pairs, ``0 <= start < end <= 24``
            (#5036). Empty when no window is declared; enforcement lands with
            the provider dispatch work, this table declares the window.
        min_wall_time_seconds: Wall-time floor — the minimum per-turn wall-clock
            budget a scheduler must allow for this provider (``>= 0``; ``0`` =
            no floor declared) (#5036).
        min_turns: Turn floor — the minimum number of turns a session must run
            before it counts as warmed for this provider (``>= 0``; ``0`` = no
            floor declared) (#5036).
        logs_prompts: Schema-locked privacy tag — whether the provider logs
            prompts. Fail-closed default ``True``: a provider is only marked
            non-logging when its row explicitly clears it (local Ollama) (#5036).
        trains_on_prompts: Schema-locked privacy tag — whether the provider
            trains on prompts. Fail-closed via :func:`validate_registry` (#5036).
        private_ok: Schema-locked privacy tag — whether private-repo content
            may be sent to this provider. Must be ``False`` whenever
            ``logs_prompts`` or ``trains_on_prompts`` is ``True``, and is locked
            to ``False`` for the providers in
            :data:`PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS` (#5036).
        embedding_models: Local embedding model ids served by this provider
            (Ollama only; empty elsewhere) (#5036).
    """

    dashboard_id: str
    conductor_id: str
    label: str
    execution_mode: str
    dispatch_mode: str
    auth_mode: str
    resource: str
    capabilities: tuple[str, ...]
    cost_per_task: float
    max_concurrency: int
    models: tuple[str, ...] = ()
    models_endpoint: str | None = None
    availability_probe: tuple[str, ...] = field(default_factory=tuple)
    required_env: tuple[str, ...] = field(default_factory=tuple)
    credential_id: str = ""
    setup_hint: str = ""
    editable: bool = False
    remote: bool = False
    experimental: bool = False
    enabled: bool = True
    cloud_mutation_allowed: bool = True
    notes: str = ""
    # Versioned-schema fields (#5036, schema 1.1.0). Privacy tags fail closed:
    # an undeclared provider is assumed to log prompts and is never private_ok.
    rpm_cap: int | None = None
    off_peak_windows: tuple[tuple[int, int], ...] = field(default_factory=tuple)
    min_wall_time_seconds: int = 0
    min_turns: int = 0
    logs_prompts: bool = True
    trains_on_prompts: bool = False
    private_ok: bool = False
    embedding_models: tuple[str, ...] = field(default_factory=tuple)

    @property
    def effective_credential_id(self) -> str:
        """Credential-probe id, defaulting to the dashboard id (LoD accessor)."""
        return self.credential_id or self.dashboard_id


# Live-models endpoint for the local Ollama server (issue #810 item 3).
# Base URL defaults to localhost (correct when the dashboard runs on the same
# host as Ollama). When the dashboard runs in WSL but Ollama runs on the Windows
# host, set DASHBOARD_OLLAMA_URL to a WSL-reachable address (e.g. the host's
# Tailscale IP) via the systemd unit. LoD: one configurable base, no nested lookups.
OLLAMA_BASE_URL = os.environ.get("DASHBOARD_OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_TAGS_ENDPOINT = f"{OLLAMA_BASE_URL}/api/tags"

#: Version of the provider registry schema (#5036). Bump on any breaking
#: change to the :class:`ProviderEntry` shape or the wire payload; additive
#: fields bump the minor. The wire contract in ``routers/providers.py``
#: re-exports this constant (DRY — one version, one definition).
PROVIDER_REGISTRY_SCHEMA_VERSION = "1.1.0"

#: Local Ollama embedding models for private-repo embeddings (#5036). The
#: first entry is the library default (``library.embeddings.embed_model``).
LOCAL_OLLAMA_EMBEDDING_MODELS: tuple[str, ...] = ("nomic-embed-text", "bge-m3")

#: Schema-locked privacy constants (#5036): these providers must always carry
#: ``private_ok=False``. Flipping one to ``True`` fails ``validate_registry``
#: at import time and the contract tests in
#: ``tests/unit/test_provider_registry_schema_5036.py``.
PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS: frozenset[str] = frozenset({"nvidia_nim_api", "meta_muse_contributor"})

_NVIDIA_NIM_MODELS = (
    "meta/llama-3.3-70b-instruct",
    "meta/llama-3.1-405b-instruct",
    "deepseek-ai/deepseek-v3.1",
)
_META_MUSE_MODELS = ("muse-ember-1.1",)

# Curated, current CLI model lists. ``models.length > 0`` is what now marks a
# provider as supporting model selection (replacing the old hardcoded
# ``_PROVIDERS_WITH_MODEL_SELECTION`` set in the remediation router).
_CLAUDE_MODELS = (
    "claude-opus-5-5",
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-fable-5-2",
    "claude-fable-5-1",
    "opus",
    "sonnet",
    "haiku",
    "claude-opus-4",
    "claude-sonnet-4",
    "claude-haiku-4",
)
_CODEX_MODELS = (
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6-luna",
    "gpt-6.1-terra",
    "gpt-6.1-sol",
    "gpt-6-astra",
    "gpt-5-codex",
    "gpt-5",
    "o4-mini",
)
_GEMINI_MODELS = ("gemini-2.5-pro", "gemini-2.5-flash")
# Cursor Agent routes to several vendors under one Cursor subscription. Grok
# models here are reached through that Cursor subscription (no SuperGrok
# plan needed) and are a distinct path from the standalone Grok CLI row
# (``grok_cli`` below), which does need a SuperGrok plan.
_CURSOR_AGENT_MODELS = (
    "auto",
    "composer-2.5",
    "composer-2.5-fast",
    # Verified with ``cursor-agent --list-models`` (Fable 5.2 1M). Not ``claude-fable-5-2``.
    "claude-fable-5-2-high",
    "grok-4.7-high",
    "grok-4.7-high-fast",
    "grok-4.7-medium",
    "grok-4.7-medium-fast",
    "grok-4.7-low",
    "grok-4.7-low-fast",
    "grok-4.7-xhigh",
    "grok-4.7-xhigh-fast",
)
_ANTIGRAVITY_MODELS = (
    "gemini-4-neon",
    "gemini-4-neon-high",
    "gemini-4-carbon",
    "gemini-helium",
    "gemini-helium-medium",
    "gemini-helium-high",
    "gemini-4-argon-high",
    "gemini-4-argon-medium",
)
_QWEN_MODELS = (
    "qwen3.8-flash",
    "qwen3.8-max",
    "qwen3.7-plus",
    "qwen3.7-max",
    "qwen3.6-flash",
    "qwen4-max-preview",
)
# Verified via `muse model-profile show` on fleet hosts (#5033).
_MUSE_MODELS = (
    "muse-ember-1.1",
    "muse-ember-1.0",
    "muse-spark-1.3",
    "muse-spark-1.3-contributor",
    "muse-wonder-1.0",
)

#: Notes for the providers retired fleet-wide by RM#1483 / RM#1505 (#1193).
_JULES_RETIRED_NOTE = (
    " Retired: the Jules workflow suite was removed fleet-wide "
    "(Repository_Management#1483, program #1505); kept for back-compat only."
)


#: The ONE canonical provider table. Order is the dashboard display order.
PROVIDER_REGISTRY: tuple[ProviderEntry, ...] = (
    ProviderEntry(
        dashboard_id="jules_cli",
        conductor_id="jules-cli",
        label="Jules CLI",
        execution_mode="remote_session",
        dispatch_mode="dashboard_local",
        auth_mode="local",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix"),
        cost_per_task=0.0,
        max_concurrency=1,
        availability_probe=("jules",),
        credential_id="jules_cli",
        setup_hint="Install Jules CLI from jules.google",
        editable=False,
        remote=True,
        enabled=False,
        notes=("Best for an operator-triggered remote Jules session from the dashboard host." + _JULES_RETIRED_NOTE),
    ),
    ProviderEntry(
        dashboard_id="jules_api",
        conductor_id="jules-api",
        label="Jules API",
        execution_mode="remote_session",
        dispatch_mode="github_actions",
        auth_mode="api_key",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix"),
        cost_per_task=0.0,
        max_concurrency=1,
        required_env=("JULES_API_KEY",),
        credential_id="jules_api",
        setup_hint="Set JULES_API_KEY environment variable",
        editable=False,
        remote=True,
        enabled=False,
        notes=(
            "Best automation backend for GitHub Actions because the documented Jules CLI login flow is interactive."
            + _JULES_RETIRED_NOTE
        ),
    ),
    ProviderEntry(
        dashboard_id="deepseek_api",
        conductor_id="deepseek-api",
        label="DeepSeek API",
        execution_mode="local_exec",
        dispatch_mode="future",
        auth_mode="api_key",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=("deepseek-flash", "deepseek-v4-pro"),
        availability_probe=("claude",),
        required_env=("DEEPSEEK_API_KEY",),
        setup_hint="Explicitly enable the DeepSeek API route and configure its credential on the host.",
        enabled=True,
        cloud_mutation_allowed=False,
        notes=(
            "Paid route through Claude CLI + DeepSeek API; requires STAFF_DEEPSEEK_API_ENABLED on the host. "
            "All Qwen/DeepSeek CLI lanes are graduated to production backlog-completion role."
        ),
    ),
    ProviderEntry(
        dashboard_id="anthropic_api",
        conductor_id="anthropic-api",
        label="Anthropic API",
        execution_mode="remote_session",
        dispatch_mode="future",
        auth_mode="api_key",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix"),
        cost_per_task=0.0,
        max_concurrency=1,
        required_env=("ANTHROPIC_API_KEY",),
        credential_id="anthropic_api",
        setup_hint="Set ANTHROPIC_API_KEY (or ANTHROPIC_API_KEY_ENV_VAR) in the runner-dashboard env or vault",
        editable=False,
        remote=True,
        enabled=False,
        notes=(
            "Issue #3123: a subscription-included $200/month credit, separate from the CLI seats above. Ships "
            "inert — no key exists yet and dispatch_mode stays 'future' until the non-CLI (Messages API) dispatch "
            "path exists; listed here for status visibility only (requirement 1), not yet selectable for a run."
        ),
    ),
    ProviderEntry(
        dashboard_id="openrouter_cli",
        conductor_id="openrouter-cli",
        label="OpenRouter CLI",
        execution_mode="local_exec",
        dispatch_mode="future",
        auth_mode="api_key",
        resource="runner",
        capabilities=("code_review",),
        cost_per_task=0.0,
        max_concurrency=1,
        availability_probe=("openrouter",),
        required_env=("OPENROUTER_API_KEY",),
        credential_id="openrouter_cli",
        setup_hint="Install the OpenRouter CLI, set OPENROUTER_API_KEY, then explicitly enable the provider",
        editable=False,
        remote=False,
        enabled=False,
        cloud_mutation_allowed=False,
        notes=(
            "Issue #5083: narrow fail-closed adapter (backend/openrouter_adapter.py) for cross-family "
            "reviews. Ships inert — enabled=False and dispatch_mode='future' until an operator enables "
            "it on the host; the adapter refuses unless enabled, keyed, and the CLI binary resolves."
        ),
    ),
    ProviderEntry(
        dashboard_id="codex_cli",
        conductor_id="codex-cli",
        label="Codex CLI",
        execution_mode="local_exec",
        dispatch_mode="github_actions",
        auth_mode="github_app",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "lint_fix", "format"),
        cost_per_task=0.02,
        max_concurrency=1,
        models=_CODEX_MODELS,
        availability_probe=("codex",),
        credential_id="codex_cli",
        setup_hint="npm i -g @openai/codex, then `codex login` (subscription, no API key)",
        editable=True,
        notes="Uses `codex exec` for branch-local remediation on a self-hosted runner.",
    ),
    ProviderEntry(
        dashboard_id="claude_code_cli",
        conductor_id="claude-cli",
        label="Claude Code CLI",
        execution_mode="local_exec",
        dispatch_mode="github_actions",
        auth_mode="github_app",
        resource="runner",
        capabilities=(
            "code_edit",
            "code_review",
            "ci_fix",
            "test_fix",
            "refactor",
            "design",
            "security",
            "doc",
        ),
        cost_per_task=0.05,
        max_concurrency=1,
        models=_CLAUDE_MODELS,
        availability_probe=("claude",),
        credential_id="claude_code_cli",
        setup_hint="npm i -g @anthropic-ai/claude-code, then `claude login` (subscription, no API key)",
        editable=True,
        notes=("Uses `claude -p` with auto permissions for branch-local remediation on a self-hosted runner."),
    ),
    ProviderEntry(
        dashboard_id="ollama",
        conductor_id="ollama-local",
        label="Ollama",
        execution_mode="local_analysis",
        dispatch_mode="future",
        auth_mode="local",
        resource="local",
        capabilities=("format", "lint_fix", "label", "comment", "doc"),
        cost_per_task=0.0,
        max_concurrency=2,
        models_endpoint=OLLAMA_TAGS_ENDPOINT,
        availability_probe=("ollama",),
        credential_id="ollama",
        setup_hint="Install from ollama.com and run `ollama serve`",
        editable=False,
        experimental=True,
        embedding_models=LOCAL_OLLAMA_EMBEDDING_MODELS,
        logs_prompts=False,
        trains_on_prompts=False,
        private_ok=True,
        notes=(
            "Useful as a low-cost analyzer or triage assistant; code-edit "
            "execution should stay gated until a stronger local agent loop is "
            "selected. Local-only: prompts never leave the host, so "
            "private_ok=True; embedding_models (nomic-embed-text, bge-m3) serve "
            "private-repo embeddings (#5036)."
        ),
    ),
    ProviderEntry(
        dashboard_id="gemini_cli",
        conductor_id="gemini-cli",
        label="Gemini CLI",
        execution_mode="local_exec",
        dispatch_mode="github_actions",
        auth_mode="local",  # Google sign-in (OAuth) held by the CLI; GOOGLE_API_KEY optional (#1588)
        resource="runner",
        capabilities=("code_edit", "refactor", "doc", "lint_fix", "format"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=_GEMINI_MODELS,
        availability_probe=("gemini",),
        required_env=(),
        credential_id="gemini_cli",
        setup_hint="npm install -g @google/gemini-cli, then run `gemini` once to sign in with Google",
        editable=True,
        notes=("Uses `gemini` CLI for local remediation and reasoning. Setup: https://aistudio.google.com/app/apikey"),
    ),
    ProviderEntry(
        dashboard_id="cline",
        conductor_id="cline-cli",
        label="Cline CLI",
        execution_mode="local_exec",
        dispatch_mode="future",
        auth_mode="local",
        resource="runner",
        capabilities=(
            "code_edit",
            "ci_fix",
            "test_fix",
            "refactor",
            "lint_fix",
            "format",
        ),
        cost_per_task=0.02,
        max_concurrency=1,
        availability_probe=("cline",),
        credential_id="cline",
        setup_hint="npm install -g cline, then run `cline auth`",
        editable=False,
        experimental=True,
        notes=(
            "Uses the `cline` CLI for local remediation; provider credentials live in "
            "`~/.cline/data/settings/providers.json` or standard API-key env vars."
        ),
    ),
    # --- Provider registry v2 (#1193) -----------------------------------------
    ProviderEntry(
        dashboard_id="antigravity",
        conductor_id="antigravity-cli",
        label="Antigravity CLI",
        execution_mode="local_exec",
        dispatch_mode="dashboard_local",
        auth_mode="local",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=_ANTIGRAVITY_MODELS,
        availability_probe=("agy",),
        credential_id="antigravity",
        setup_hint="Install Antigravity CLI (agy), then sign in with your Google account (subscription; no API key)",
        editable=True,
        notes=(
            "Uses `agy --print --output-format stream-json` for headless branch-local "
            "remediation on the dashboard node; the CLI carries its own login session."
        ),
    ),
    ProviderEntry(
        dashboard_id="cursor_agent",
        conductor_id="cursor-agent",
        label="Cursor Agent",
        execution_mode="local_exec",
        dispatch_mode="dashboard_local",
        auth_mode="local",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=_CURSOR_AGENT_MODELS,
        availability_probe=("cursor-agent",),
        credential_id="cursor_agent",
        setup_hint="Install Cursor CLI (cursor-agent) on the node, then `cursor-agent login`",
        editable=True,
        cloud_mutation_allowed=False,
        notes=(
            "Uses `cursor-agent -p` for headless branch-local remediation. Grok models here "
            "are reached through the Cursor subscription (no SuperGrok plan needed); the "
            "standalone Grok CLI is a separate row (`grok_cli`). Cloud dispatch is hard-gated "
            "non-mutating (#4081, ADR-0007): a Cursor cloud agent cannot reach the local "
            "fleet-gh wrapper, so it cannot authenticate as the fleet bot for a mutating action."
        ),
    ),
    ProviderEntry(
        dashboard_id="grok_cli",
        conductor_id="grok-cli",
        label="Grok CLI",
        execution_mode="local_exec",
        dispatch_mode="future",
        auth_mode="local",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        availability_probe=("grok",),
        credential_id="grok_cli",
        setup_hint="Install the standalone Grok CLI (`grok`), then sign in (requires a SuperGrok plan)",
        editable=False,
        enabled=False,
        notes=(
            "Issue #4130: registry row for the standalone Grok Build CLI, distinct from the "
            "Cursor-hosted Grok models (`cursor_agent`, no SuperGrok needed) and from the Grok "
            "Bot assistant (`docs/agents/grok.md`, `agent-grok` principal). Ships inert — no "
            "staff launch adapter exists yet; session spawn (#4131), auth health (#4132), usage "
            "tracking (#4133) and docs (#4134) land in the sibling issues."
        ),
    ),
    ProviderEntry(
        dashboard_id="qwen_cli",
        conductor_id="qwen-cli",
        label="Qwen Code CLI",
        execution_mode="local_exec",
        dispatch_mode="future",
        auth_mode="api_key",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=_QWEN_MODELS,
        availability_probe=("qwen",),
        required_env=("QWENCLOUD_TOKEN_PLAN_API_KEY", "BAILIAN_TOKEN_PLAN_API_KEY"),
        credential_id="qwen_cli",
        setup_hint=(
            "npm i -g @qwen-code/qwen-code, then set the QwenCloud Token Plan key "
            "(QWENCLOUD_TOKEN_PLAN_API_KEY) in /etc/runner-dashboard/qwen.env"
        ),
        editable=False,
        enabled=True,
        notes=(
            "QwenCloud Token Plan subscription (sk-sp- keys), not pay-as-you-go. Opt in per role "
            "via `providers:`; excluded from default failover until health monitoring lands. "
            "See docs/agents/qwen-cli.md."
        ),
    ),
    ProviderEntry(
        dashboard_id="muse_cli",
        conductor_id="muse-cli",
        label="Muse Code CLI",
        execution_mode="local_exec",
        dispatch_mode="dashboard_local",
        auth_mode="local",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=_MUSE_MODELS,
        availability_probe=("muse",),
        credential_id="muse_cli",
        setup_hint=(
            "Install Muse Code CLI (`muse`), then `muse login` (device-code OAuth) or set META_API_KEY on the host"
        ),
        editable=False,
        enabled=False,
        cloud_mutation_allowed=False,
        notes=(
            "Issue #5033: registry/inventory row for the Muse Code CLI (`muse exec`) lane. "
            "Auth/billing prerequisite per host: `muse login` device-code OAuth (stored at "
            "`~/.config/muse/auth.json`) or a billed `META_API_KEY`; binary presence alone "
            "does not prove auth — `scripts/launchers/launch-muse-lane.ps1` fails closed "
            "with MUSE_AUTH_MISSING when neither is present. Ships inert for dispatch "
            "(enabled=False, like grok_cli) until a dashboard dispatch adapter lands; the "
            "headless launcher lane and muse-cli-* session inventory are live today."
        ),
    ),
    ProviderEntry(
        dashboard_id="opencode_cli",
        conductor_id="opencode-cli",
        label="OpenCode CLI (free-promo, public repos only)",
        execution_mode="local_exec",
        dispatch_mode="dashboard_local",
        auth_mode="local",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=("opencode/big-pickle",),
        availability_probe=("opencode",),
        credential_id="opencode_cli",
        setup_hint="Install the OpenCode CLI (`opencode`); promo models need no paid key",
        editable=False,
        enabled=False,
        cloud_mutation_allowed=False,
        notes=(
            "Issue #5082: headless lane provider; promo models are tier=free-promo, public_only. "
            "Catalog/TTL/quota breaker: backend/opencode_catalog.py; launcher: "
            "scripts/launchers/launch-opencode-lane.ps1. Ships inert for dispatch (enabled=False)."
        ),
    ),
    ProviderEntry(
        dashboard_id="subq_api",
        conductor_id="subq-api",
        label="SubQ (OpenAI-compatible prepaid)",
        execution_mode="local_exec",
        dispatch_mode="future",
        auth_mode="api_key",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        availability_probe=("codex",),
        required_env=("SUBQ_API_KEY", "SUBQ_BASE_URL"),
        credential_id="subq_api",
        setup_hint=(
            "Set SUBQ_API_KEY and SUBQ_BASE_URL in /etc/runner-dashboard/subq.env; "
            "traffic runs through the Codex CLI's OpenAI-compatible transport"
        ),
        editable=False,
        enabled=True,
        notes=(
            "Issue #4991: SubQ is a prepaid fixed-budget provider reached through the Codex "
            "CLI's OPENAI_BASE_URL/OPENAI_API_KEY transport. It is gated by the prepaid "
            "allowlist (config/staff_prepaid_allowlist.json), never by plan windows."
        ),
    ),
    # --- Gate 0 WP1 (#5036): versioned-schema providers, shipped inert -------
    ProviderEntry(
        dashboard_id="nvidia_nim_api",
        conductor_id="nvidia-nim-api",
        label="NVIDIA NIM API (free tier)",
        execution_mode="remote_session",
        dispatch_mode="future",
        auth_mode="api_key",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=_NVIDIA_NIM_MODELS,
        required_env=("NVIDIA_API_KEY",),
        credential_id="nvidia_nim_api",
        setup_hint="Set NVIDIA_API_KEY in the runner-dashboard env; free-tier account only",
        editable=False,
        remote=True,
        enabled=False,
        rpm_cap=40,
        off_peak_windows=((0, 6),),
        min_wall_time_seconds=120,
        min_turns=2,
        logs_prompts=True,
        trains_on_prompts=True,
        private_ok=False,
        cloud_mutation_allowed=False,
        notes=(
            "Issue #5036 (Gate 0 WP1): schema row only — ships inert (no "
            "dispatch path yet; enabled=False, dispatch_mode='future'). The "
            "NIM free tier logs prompts and trains on them, so private_ok is "
            "locked to False "
            "(PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS): public content only, "
            "never private-repo prompts. RPM/off-peak/floor values are the "
            "schema declarations the dispatch work must re-verify against the "
            "account limits before enabling."
        ),
    ),
    ProviderEntry(
        dashboard_id="meta_muse_contributor",
        conductor_id="meta-muse-contributor",
        label="Meta Muse Contributor Mode",
        execution_mode="remote_session",
        dispatch_mode="future",
        auth_mode="api_key",
        resource="runner",
        capabilities=("code_edit", "ci_fix", "test_fix", "refactor", "doc"),
        cost_per_task=0.0,
        max_concurrency=1,
        models=_META_MUSE_MODELS,
        required_env=("META_MUSE_API_KEY",),
        credential_id="meta_muse_contributor",
        setup_hint="Contributor Mode credentials on the host; public content only",
        editable=False,
        remote=True,
        enabled=False,
        rpm_cap=40,
        off_peak_windows=((0, 6),),
        min_wall_time_seconds=120,
        min_turns=2,
        logs_prompts=True,
        trains_on_prompts=True,
        private_ok=False,
        notes=(
            "Issue #5036 (Gate 0 WP1): schema row only — ships inert (no "
            "dispatch path yet; enabled=False, dispatch_mode='future'). "
            "Contributor Mode logs prompts and trains on them, so private_ok "
            "is locked to False (PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS): "
            "public content only, never private-repo prompts. RPM/off-peak/"
            "floor values are schema declarations for the dispatch work to "
            "re-verify before enabling."
        ),
    ),
)

# Staff and older clients historically used several spellings for the same
# provider. Keep those input aliases here so every consumer resolves identity
# against the canonical dashboard id instead of maintaining its own map.
PROVIDER_ID_COMPATIBILITY: dict[str, str] = {
    "claude": "claude_code_cli",
    "claude-cli": "claude_code_cli",
    "claude-code": "claude_code_cli",
    "codex": "codex_cli",
    "codex-cli": "codex_cli",
    "gemini": "gemini_cli",
    "gemini-cli": "gemini_cli",
    "agy": "antigravity",
    "anthropic-api": "anthropic_api",
    "deepseek-api": "deepseek_api",
    "cursor-agent": "cursor_agent",
    "grok": "grok_cli",
    "grok-cli": "grok_cli",
    "qwen": "qwen_cli",
    "qwen-code": "qwen_cli",
    "muse": "muse_cli",
    "muse-cli": "muse_cli",
    "subq": "subq_api",
    "subq-api": "subq_api",
    "ollama-local": "ollama",
    "claude-ollama": "ollama",
    "claude_ollama": "ollama",
    "nvidia-nim": "nvidia_nim_api",
    "nvidia-nim-api": "nvidia_nim_api",
    "meta-muse": "meta_muse_contributor",
    "meta-muse-contributor": "meta_muse_contributor",
}


def canonical_provider_id(provider_id: str) -> str:
    """Resolve a canonical dashboard id or historical spelling.

    Raises ``KeyError`` for unknown ids so boundary callers cannot silently
    route an unregistered provider.
    """
    normalized = provider_id.strip().lower()
    if not normalized:
        raise KeyError("provider id must be non-empty")
    canonical_ids = {entry.dashboard_id for entry in PROVIDER_REGISTRY}
    canonical_id = PROVIDER_ID_COMPATIBILITY.get(normalized, normalized)
    if canonical_id not in canonical_ids:
        raise KeyError(f"unknown provider id: {provider_id!r}")
    return canonical_id


def validate_registry(entries: tuple[ProviderEntry, ...] = PROVIDER_REGISTRY) -> None:
    """Assert the canonical table's invariants (Design by Contract).

    Postconditions (asserted):
        - dashboard ids are unique and non-empty,
        - conductor ids are unique and non-empty,
        - each ``auth_mode`` is an allowed auth kind,
        - each ``resource`` is an allowed resource,
        - every capability is an allowed conductor capability,
        - ``cost_per_task >= 0`` and ``max_concurrency >= 1``,
        - every ``local_exec`` provider declares an ``availability_probe``
          (the per-node CLI probe, #1193, has nothing to check otherwise),
        - ``enabled`` is a real bool,
        - schema fields are well-formed: ``rpm_cap`` is ``None`` or ``>= 1``,
          every off-peak window is a UTC half-open pair inside ``[0, 24]``,
          and the wall-time/turn floors are ``>= 0`` (#5036),
        - privacy contract (#5036): ``private_ok`` is ``False`` whenever
          ``logs_prompts`` or ``trains_on_prompts`` is ``True``, and always
          ``False`` for :data:`PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS`.

    Raises:
        AssertionError: If any invariant is violated.
    """
    dashboard_ids = [e.dashboard_id for e in entries]
    conductor_ids = [e.conductor_id for e in entries]
    assert all(dashboard_ids), "every entry needs a non-empty dashboard_id"
    assert all(conductor_ids), "every entry needs a non-empty conductor_id"
    assert len(dashboard_ids) == len(set(dashboard_ids)), "duplicate dashboard_id"
    assert len(conductor_ids) == len(set(conductor_ids)), "duplicate conductor_id"
    canonical_dashboard_ids = {entry.dashboard_id for entry in PROVIDER_REGISTRY}
    for alias, target in PROVIDER_ID_COMPATIBILITY.items():
        assert alias == alias.strip().lower(), f"provider alias must be normalized: {alias!r}"
        assert alias not in canonical_dashboard_ids, f"provider alias shadows a canonical id: {alias!r}"
        assert target in canonical_dashboard_ids, f"provider alias targets unknown id: {target!r}"
    for e in entries:
        assert e.auth_mode in AUTH_KINDS, f"{e.dashboard_id}: bad auth_mode {e.auth_mode!r}"
        assert e.resource in RESOURCES, f"{e.dashboard_id}: bad resource {e.resource!r}"
        assert e.cost_per_task >= 0.0, f"{e.dashboard_id}: negative cost"
        assert e.max_concurrency >= 1, f"{e.dashboard_id}: max_concurrency < 1"
        assert isinstance(e.enabled, bool), f"{e.dashboard_id}: enabled must be bool"
        assert isinstance(e.cloud_mutation_allowed, bool), f"{e.dashboard_id}: cloud_mutation_allowed must be bool"
        assert e.rpm_cap is None or e.rpm_cap >= 1, f"{e.dashboard_id}: bad rpm_cap {e.rpm_cap!r}"
        for window in e.off_peak_windows:
            start, end = window
            assert 0 <= start < end <= 24, f"{e.dashboard_id}: bad off_peak window {window!r}"
        assert e.min_wall_time_seconds >= 0, f"{e.dashboard_id}: bad min_wall_time_seconds"
        assert e.min_turns >= 0, f"{e.dashboard_id}: bad min_turns"
        assert isinstance(e.logs_prompts, bool), f"{e.dashboard_id}: logs_prompts must be bool"
        assert isinstance(e.trains_on_prompts, bool), f"{e.dashboard_id}: trains_on_prompts must be bool"
        assert isinstance(e.private_ok, bool), f"{e.dashboard_id}: private_ok must be bool"
        assert not (e.private_ok and (e.logs_prompts or e.trains_on_prompts)), (
            f"{e.dashboard_id}: private_ok must be False when logs_prompts or trains_on_prompts is True"
        )
        assert e.dashboard_id not in PRIVATE_OK_LOCKED_FALSE_PROVIDER_IDS or e.private_ok is False, (
            f"{e.dashboard_id}: private_ok is schema-locked to False"
        )
        if e.execution_mode == "local_exec":
            assert e.availability_probe, f"{e.dashboard_id}: local_exec provider needs an availability_probe"
        for cap in e.capabilities:
            assert cap in CAPABILITIES, f"{e.dashboard_id}: bad capability {cap!r}"


def by_dashboard_id() -> dict[str, ProviderEntry]:
    """Return the table keyed by dashboard id (flat lookup, LoD)."""
    return {e.dashboard_id: e for e in PROVIDER_REGISTRY}


def selectable_entries(
    entries: tuple[ProviderEntry, ...] = PROVIDER_REGISTRY,
) -> tuple[ProviderEntry, ...]:
    """Providers the dashboard UI may offer in pickers (``enabled`` rows only)."""
    return tuple(e for e in entries if e.enabled)


def cloud_mutation_allowed(provider_id: str) -> bool:
    """Whether the registry permits mutating cloud dispatch for ``provider_id`` (#4081).

    Resolves aliases via :func:`canonical_provider_id` first. A provider id
    with no registry row returns ``True`` (there is no row to consult here);
    callers that need a closed-world provider list already enforce that via
    :func:`canonical_provider_id` raising ``KeyError``. A registered row with
    ``cloud_mutation_allowed=False`` (e.g. Cursor cloud agents, ADR-0007)
    returns ``False`` regardless of ``enabled``.
    """
    try:
        canonical_id = canonical_provider_id(provider_id)
    except KeyError:
        return True
    return by_dashboard_id()[canonical_id].cloud_mutation_allowed


def private_ok_for(provider_id: str) -> bool:
    """Whether ``provider_id`` may receive private-repo content (#5036).

    Fails closed: unknown ids return ``False`` (never claim private content
    is safe for an unregistered provider). Registered rows return their
    schema-locked ``private_ok`` tag via :func:`canonical_provider_id`.
    """
    try:
        canonical_id = canonical_provider_id(provider_id)
    except KeyError:
        return False
    return by_dashboard_id()[canonical_id].private_ok


def selectable_conductor_ids(
    entries: tuple[ProviderEntry, ...] = PROVIDER_REGISTRY,
) -> frozenset[str]:
    """Hyphen ids operators may select; used by UI contract tests."""
    return frozenset(e.conductor_id for e in selectable_entries(entries))


# Fail closed at import time: a malformed edit to the table is a hard error.
validate_registry()
