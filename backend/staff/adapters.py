"""Provider adapters: how each coding CLI is launched and how its output is read.
One adapter per CLI: pure data + build_command / parse_line.
Adapters never spawn anything themselves; runner.py owns the subprocess.
Unattended runs never bypass CLI permissions (#1586).
"""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from agent_remediation.provider_registry import _ANTIGRAVITY_MODELS, _CURSOR_AGENT_MODELS, canonical_provider_id
from staff.adapter_policies import (
    _CHAT_BYPASS_FLAGS,
    _CHAT_READ_ONLY_FLAGS,
    CHAT_READ_ONLY_TOOLS,
    CLAUDE_WRITE_TOOLS,
    PERMISSION_BYPASS_FLAGS,
    PERMISSION_GATE_FLAGS,
    READ_ONLY_RUN_PROVIDERS,
    READ_ONLY_RUN_SHELL_ALLOW,
    READ_ONLY_RUN_SHELL_DENY,
    SCOPED_SHELL_FAIL_CLOSED_ROLES,
    SCOPED_SHELL_ROLES,
    UNATTENDED_SHELL_ALLOW,
    UNATTENDED_SHELL_DENY,
    ChatReadOnlyUnsupportedError,
    UnattendedUnsupportedError,
    _extract_text,
    _extract_usage,
    claude_allowed_tools,
    claude_read_only_run_tools,
    claude_unattended_tools,
    gemini_policy_toml,
    grok_unattended_flags,
    unattended_argv_bypass_flags,
)
from staff.anthropic_api_provider import build_adapter as _build_anthropic_api_adapter
from staff.deepseek_provider import deepseek_available, deepseek_environment
from staff.git_identity import staff_git_identity_env
from staff.lesson_evidence import has_supported_assistant_answer
from staff.provider_defaults import default_model_for_provider
from staff.qwen_provider import (
    QWEN_DEFAULT_MODEL,
    QWEN_TOKEN_PLAN_BASE_URL,
    qwen_api_key_env,
    qwen_available,
)
from staff.run_events import LESSON_EVIDENCE_ASSISTANT_ANSWER
from staff.staff_result import apply_output_schema
from staff.subq_provider import SUBQ_DEFAULT_MODEL, subq_available, subq_environment

from staff import ollama_env

# Provider ids used by staff roles (mapped to provider_registry.py via canonical_provider_id).
ProviderId = str

# ``agy`` is a Windows binary reached through WSL interop, whose command line is capped near 32 K
# characters; a longer argv fails with ``agy: Invalid argument`` (#2744). Longer prompts go on stdin.
AGY_MAX_ARGV_PROMPT_CHARS = 16_000


def _cursor_agent_sandbox_mode() -> str:
    """Cursor's sandbox is unavailable on Windows; fleet runs must not pass ``enabled`` there."""
    if sys.platform == "win32":
        return "disabled"
    return "enabled"


__all__ = [
    "ADAPTERS",
    "AGY_MAX_ARGV_PROMPT_CHARS",
    "CHAT_READ_ONLY_TOOLS",
    "CLAUDE_WRITE_TOOLS",
    "ChatReadOnlyUnsupportedError",
    "PERMISSION_BYPASS_FLAGS",
    "PERMISSION_GATE_FLAGS",
    "ProviderAdapter",
    "ProviderId",
    "READ_ONLY_RUN_PROVIDERS",
    "READ_ONLY_RUN_SHELL_ALLOW",
    "READ_ONLY_RUN_SHELL_DENY",
    "UNATTENDED_SHELL_ALLOW",
    "UNATTENDED_SHELL_DENY",
    "UnattendedUnsupportedError",
    "_CHAT_BYPASS_FLAGS",
    "_CHAT_READ_ONLY_FLAGS",
    "available_providers",
    "chat_only_providers",
    "claude_allowed_tools",
    "claude_read_only_run_tools",
    "claude_unattended_tools",
    "gemini_policy_toml",
    "unattended_providers",
]


@dataclass(frozen=True)
class ProviderAdapter:
    """Launch recipe for one CLI provider."""

    provider_id: ProviderId
    label: str
    executable: str
    # argv template; ``{prompt}``, ``{model}``, ``{workdir}``, ``{gitdir}`` and ``{policy}`` are substituted.
    argv: tuple[str, ...]
    default_model: str | None = None
    models: tuple[str, ...] = ()
    # When True the prompt is written to stdin instead of an argv slot.
    prompt_via_stdin: bool = False
    json_lines: bool = False
    max_concurrency: int = 1
    notes: str = ""
    extra_env: dict[str, str] = field(default_factory=dict)
    # Env computed at launch (e.g. the Ollama URL, which depends on the host network).
    env_builder: Callable[[], dict[str, str]] | None = None
    # RM agent id used for issue leases; ``None`` means the provider id itself.
    lease_as: str | None = None
    # False when the CLI cannot run unattended without a permission bypass (#1586).
    unattended: bool = True
    # Renders the permission policy file the ``{policy}`` slot points at.
    policy_text: Callable[[], str] | None = None
    # Whether chat turns print JSON lines; ``None`` means the same as unattended runs.
    chat_json_lines: bool | None = None
    installed_override: Callable[[], bool] | None = None

    @property
    def chat_json(self) -> bool:
        return self.json_lines if self.chat_json_lines is None else self.chat_json_lines

    @property
    def lease_agent(self) -> str:
        return self.lease_as or self.provider_id

    def runtime_env(self) -> dict[str, str]:
        return {**self.extra_env, **(self.env_builder() if self.env_builder else {})}

    @property
    def permission_gate_flag(self) -> str | None:
        """The argv flag stating this provider's permission posture (#4783).

        ``None`` when the template declares no gate; every shipped adapter does.
        """
        return next((flag for flag in PERMISSION_GATE_FLAGS if flag in self.argv), None)

    def build_command(
        self,
        prompt: str,
        workdir: str,
        model: str | None = None,
        *,
        gitdir: str | None = None,
        policy: str | None = None,
        read_only: bool = False,
        session_id: str | None = None,
        output_schema: dict | None = None,
        role: str | None = None,
    ) -> list[str]:
        """Return argv for one unattended run.

        Pre: ``prompt`` non-empty; ``gitdir`` defaults to ``workdir``; ``policy`` is the
        rendered ``policy_text()`` path. Post: no unexpanded ``{...}`` slot, the
        template's :data:`PERMISSION_GATE_FLAGS` entry survives (#4783), and no
        :data:`PERMISSION_BYPASS_FLAGS` entry; ``read_only`` implies no :data:`CLAUDE_WRITE_TOOLS`
        tool is allowed. Raises :class:`UnattendedUnsupportedError` when unsupported.
        ``output_schema`` (#3619) goes to :func:`staff.staff_result.apply_output_schema`.
        """
        assert prompt.strip(), "prompt must be non-empty"  # noqa: S101
        if not self.unattended:
            raise UnattendedUnsupportedError(
                f"provider {self.provider_id!r} cannot run unattended without bypassing its permissions (#1586)"
            )
        if read_only and self.provider_id not in READ_ONLY_RUN_PROVIDERS:
            raise UnattendedUnsupportedError(
                f"provider {self.provider_id!r} has no code-read-only unattended mode (#1659)"
            )
        if role in SCOPED_SHELL_FAIL_CLOSED_ROLES and not read_only and "--allowedTools" not in self.argv:
            raise UnattendedUnsupportedError(
                f"provider {self.provider_id!r} cannot apply the scoped {role} shell allowlist; refusing to fall open"
            )
        chosen_model = model or self.default_model or default_model_for_provider(self.provider_id) or ""
        if chosen_model and self.models and chosen_model not in self.models and chosen_model != "m":
            raise ValueError(
                f"unknown model {chosen_model!r} for provider {self.provider_id!r} (allowed: {', '.join(self.models)})"
            )
        slots = {
            "{prompt}": prompt,
            "{model}": chosen_model,
            "{workdir}": workdir,
            "{gitdir}": gitdir or workdir,
            "{policy}": policy or "",
        }
        out: list[str] = [self.executable]
        # Read-only Codex must not inherit writable roots or network permissions.
        argv = self.argv
        if read_only and self.provider_id == "codex":
            assert argv[: len(_UNATTENDED_CODEX)] == _UNATTENDED_CODEX, "unknown Codex sandbox template"  # noqa: S101
            argv = _READ_ONLY_CODEX + argv[len(_UNATTENDED_CODEX) :]
        for part in argv:
            if part in ("{model}", "{policy}") and not slots[part]:
                # Drop the flag that precedes an empty slot.
                if out and out[-1].startswith("-"):
                    out.pop()
                continue
            for slot, value in slots.items():
                part = part.replace(slot, value)
            out.append(part)
        if read_only:
            ro_allowed, ro_denied = claude_read_only_run_tools()
            for idx, item in enumerate(out):
                if item == "--allowedTools" and idx + 1 < len(out):
                    out[idx + 1] = ro_allowed
                elif item == "--disallowedTools" and idx + 1 < len(out):
                    out[idx + 1] = ro_denied
            if "--allowedTools" in out:
                allowed_entries = out[out.index("--allowedTools") + 1].split(",")
                assert not any(tool in allowed_entries for tool in CLAUDE_WRITE_TOOLS), (  # noqa: S101
                    "allowed tools must not contain write tools in read-only mode"
                )
            if self.provider_id == "antigravity" and "--mode" in out:
                out[out.index("--mode") + 1] = "plan"
        if role is not None and role in SCOPED_SHELL_ROLES and not read_only and "--allowedTools" in out:
            scoped_allowed, scoped_denied = SCOPED_SHELL_ROLES[role]()
            out[out.index("--allowedTools") + 1] = scoped_allowed
            if "--disallowedTools" in out:
                out[out.index("--disallowedTools") + 1] = scoped_denied
            # Prefix rules cannot see ``-p`` or ``&&``. The settings hook is that gate.
            # Plan passes ``<workdir>``; write the file only once that directory exists.
            from staff.board_secretary_bash_hook import launch_settings_path

            out.extend(["--settings", str(launch_settings_path(workdir, role=role))])
        if self.provider_id == "cursor-agent" and "--sandbox" in out:
            out[out.index("--sandbox") + 1] = _cursor_agent_sandbox_mode()
        if session_id:
            if self.provider_id in ("codex", "ollama"):
                # Resume applies this invocation's config; retain explicit launch options.
                out[-1:] = ["resume", session_id, prompt]
            elif self.provider_id == "antigravity":
                out.extend(["--conversation", session_id])
            else:
                out.extend(["--resume", session_id])
        if output_schema is not None:
            apply_output_schema(self.provider_id, out, workdir, output_schema)
        assert not any(slot in p for p in out for slot in slots)  # noqa: S101
        if (gate := self.permission_gate_flag) is not None:
            assert gate in out, f"unattended argv lost its {gate!r} permission gate (#4783)"  # noqa: S101
        assert not unattended_argv_bypass_flags(self.provider_id, out), "unattended argv must never bypass permissions"  # noqa: S101
        return out

    def chat_argv(
        self,
        prompt: str,
        workdir: str,
        model: str | None = None,
        session_id: str | None = None,
        read_only_tools: Sequence[str] = (),
        images: Sequence[str] = (),
    ) -> list[str]:
        """Return argv for a read-only chat turn (SC-B4 #1307, hardened by #1484).

        Pre: ``prompt`` non-empty; every ``read_only_tools`` name is in :data:`CHAT_READ_ONLY_TOOLS`.
        Post: carries the provider's read-only flag on fresh *and* resumed turns, never a
        bypass flag; resumes ``session_id`` when given. Raises :class:`ChatReadOnlyUnsupportedError`
        instead of running writable when the provider has no known read-only mode.
        """
        assert prompt.strip(), "prompt must be non-empty"  # noqa: S101
        if self.provider_id not in _CHAT_READ_ONLY_FLAGS:
            raise ChatReadOnlyUnsupportedError(
                f"provider {self.provider_id!r} has no read-only chat mode; refusing the turn"
            )
        image_rules: list[str] = []
        if images and self.provider_id == "claude":
            prompt += "\nInspect these images with Read. Do not repeat file paths or raw data.\n" + "\n".join(images)
            if "view_file" not in read_only_tools:
                # Ungrounded seat: scope Read to the staged copies only; a bare
                # Read would pre-approve reading any path the service can read.
                for staged in images:
                    if any(ch in staged for ch in ",()"):
                        raise ValueError(f"staged image path contains rule metacharacters: {staged!r}")
                    image_rules.append(f"Read({staged})")
            # Grounded seats already carry view_file (bare Read) from grounding.
        allowed = claude_allowed_tools(read_only_tools) + image_rules
        chosen_model = model or self.default_model or default_model_for_provider(self.provider_id) or ""
        if self.provider_id == "deepseek-api" and chosen_model not in self.models:
            raise ValueError("unsupported DeepSeek model")
        read_only = list(_CHAT_READ_ONLY_FLAGS[self.provider_id])
        if self.provider_id in ("claude", "claude-ollama", "anthropic-api", "deepseek-api"):
            cmd = [
                self.executable,
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--verbose",
            ]
            cmd += read_only + ["--disallowedTools", ",".join(CLAUDE_WRITE_TOOLS)]
            if self.provider_id == "deepseek-api":
                # Explicit allowlist also excludes separately billed web search/fetch.
                cmd += ["--tools", ",".join(read_only_tools)]
            if allowed:
                cmd += ["--allowedTools", ",".join(allowed)]
            if session_id:
                cmd += ["--resume", session_id]
        elif self.provider_id in ("codex", "ollama"):
            cmd = [self.executable, "exec"]
            if self.provider_id == "ollama":
                cmd += ["--oss", "--local-provider", "ollama"]
            cmd += read_only + (["resume"] if session_id else []) + ["--json", "--skip-git-repo-check"]
            if self.provider_id == "codex":
                for image in images:
                    cmd += ["--image", image]
            if session_id:
                cmd.append(session_id)
        elif self.provider_id == "antigravity":
            cmd = [self.executable, *(["--print", prompt] if self.chat_stdin(prompt) is None else [])]
            cmd += ["--output-format", "stream-json", "--add-dir", workdir, *read_only]
            if session_id:
                cmd += ["--conversation", session_id]
        elif self.provider_id == "cursor-agent":
            cmd = [
                self.executable,
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--workspace",
                workdir,
            ]
            cmd += read_only
            if session_id:
                cmd += ["--resume", session_id]
        elif self.provider_id == "qwen":
            cmd = [
                self.executable,
                "--auth-type",
                "openai",
                "--output-format",
                "stream-json",
                "--channel",
                "CI",
                *read_only,
            ]
        else:  # gemini
            cmd = [self.executable, "-p", prompt, *read_only]
            if session_id:
                cmd += ["--resume", session_id]

        if chosen_model:
            cmd += ["--model", chosen_model]
        if self.provider_id in ("codex", "ollama", "qwen"):
            cmd.append(prompt)
        assert not _CHAT_BYPASS_FLAGS & set(cmd), "chat argv must never bypass permissions"  # noqa: S101
        return cmd

    def chat_stdin(self, prompt: str) -> str | None:
        """Return the text to pipe on stdin for a chat turn, or None when the prompt rides in argv.

        Post: only antigravity with a prompt over :data:`AGY_MAX_ARGV_PROMPT_CHARS` returns the prompt
        (and :meth:`chat_argv` then omits ``--print <prompt>``); every other case returns None.
        """
        if self.provider_id == "antigravity" and len(prompt) > AGY_MAX_ARGV_PROMPT_CHARS:
            return prompt
        return None

    def parse_line(self, line: str) -> dict[str, Any]:
        """Turn one stdout line into a flat event.

        JSON-lines providers yield ``{"kind": <type>, "text": <best-effort text>,
        "usage": {...}?, "raw": <dict>}``. Plain-text providers yield
        ``{"kind": "text", "text": line}``. Never raises on malformed input.
        """
        stripped = line.rstrip("\r\n")
        if not self.json_lines or not stripped.startswith("{"):
            return {"kind": "text", "text": stripped}
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError:
            return {"kind": "text", "text": stripped}
        if not isinstance(raw, dict):
            return {"kind": "text", "text": stripped}
        kind = str(raw.get("type") or raw.get("event") or raw.get("kind") or "json")
        text = _extract_text(raw)
        event: dict[str, Any] = {"kind": kind, "text": text, "raw": raw}
        if has_supported_assistant_answer(self.provider_id, raw, text):
            event["lesson_evidence"] = LESSON_EVIDENCE_ASSISTANT_ANSWER
        usage = _extract_usage(raw)
        if usage:
            event["usage"] = usage
        return event

    def installed(self) -> bool:
        return self.installed_override() if self.installed_override else shutil.which(self.executable) is not None


_CLAUDE_ALLOWED, _CLAUDE_DENIED = claude_unattended_tools()
_UNATTENDED_CLAUDE = (
    "-p",
    "{prompt}",
    "--output-format",
    "stream-json",
    "--verbose",
    "--permission-mode",
    "dontAsk",
    "--permission-prompts",
    "none",
    "--allowedTools",
    _CLAUDE_ALLOWED,
    "--disallowedTools",
    _CLAUDE_DENIED,
    "--model",
    "{model}",
)
_READ_ONLY_CODEX = ("exec", "--sandbox", "read-only", "--skip-git-repo-check", "--json")
# workspace-write confines writes to the worktree plus its git common dir (where
# a linked worktree's commits land); the network stays on for push and gh.
_UNATTENDED_CODEX = (
    "exec",
    "--sandbox",
    "workspace-write",
    "--add-dir",
    "{gitdir}",
    "-c",
    "sandbox_workspace_write.network_access=true",
    "--skip-git-repo-check",
    "--json",
)
_GROK_ALLOW, _GROK_DENY = grok_unattended_flags()
_UNATTENDED_GROK = (
    "-p",
    "{prompt}",
    "--output-format",
    "stream-json",
    "--allow",
    _GROK_ALLOW,
    "--deny",
    _GROK_DENY,
    "--permission-mode",
    "dontAsk",
    "--cwd",
    "{workdir}",
    "--model",
    "{model}",
)

ADAPTERS: dict[ProviderId, ProviderAdapter] = {
    "claude": ProviderAdapter(
        provider_id="claude",
        label="Claude Code CLI",
        executable="claude",
        argv=_UNATTENDED_CLAUDE,
        default_model="sonnet",
        json_lines=True,
        notes=(
            "Emits usage + total_cost_usd in the final result event. dontAsk with a declared tool allow-list: "
            "listed tools and shell prefixes run, anything else is refused instead of prompted (#1586)."
        ),
    ),
    "anthropic-api": _build_anthropic_api_adapter(ProviderAdapter, _UNATTENDED_CLAUDE),
    "deepseek-api": ProviderAdapter(
        provider_id="deepseek-api",
        label="DeepSeek API (explicit opt-in)",
        executable="claude",
        argv=_UNATTENDED_CLAUDE,
        default_model="deepseek-v4-pro",
        models=("deepseek-flash", "deepseek-v4-pro"),
        json_lines=True,
        unattended=True,
        installed_override=deepseek_available,
        env_builder=deepseek_environment,
        notes="Paid API; requires explicit host enablement (STAFF_DEEPSEEK_API_ENABLED) and provider selection.",
    ),
    "codex": ProviderAdapter(
        provider_id="codex",
        label="Codex CLI",
        executable="codex",
        argv=(*_UNATTENDED_CODEX, "--model", "{model}", "{prompt}"),
        json_lines=True,
        chat_json_lines=True,
        notes=(
            "--json events carry the answer (item.completed agent_message) and tokens (turn.completed). The "
            "workspace-write sandbox replaces the old approvals bypass (#1586)."
        ),
    ),
    "antigravity": ProviderAdapter(
        provider_id="antigravity",
        label="Antigravity CLI (agy)",
        executable="agy",
        argv=(
            "--print",
            "{prompt}",
            "--output-format",
            "stream-json",
            "--add-dir",
            "{workdir}",
            "--add-dir",
            "{gitdir}",
            "--mode",
            "auto",
            "--model",
            "{model}",
        ),
        default_model="gemini-helium-high",
        models=_ANTIGRAVITY_MODELS,
        json_lines=True,
        unattended=True,
        notes=(
            "Unattended ``--mode auto`` with explicit shell permissions (#2243); native Linux ``agy`` on WSL PATH; "
            "run ``agy`` for Google OAuth sign-in."
        ),
    ),
    "gemini": ProviderAdapter(
        provider_id="gemini",
        label="Gemini CLI",
        executable="gemini",
        argv=(
            "-p",
            "{prompt}",
            "--approval-mode",
            "auto_edit",
            "--policy",
            "{policy}",
            "--output-format",
            "stream-json",
            "--model",
            "{model}",
        ),
        json_lines=True,
        policy_text=gemini_policy_toml,
        # Workspace trust only: an untrusted folder silently resets --approval-mode to default.
        extra_env={"GEMINI_CLI_TRUST_WORKSPACE": "true"},
        notes="auto_edit plus a generated policy: edits land, shell commands run only when the policy allows them.",
    ),
    "cursor-agent": ProviderAdapter(
        provider_id="cursor-agent",
        label="Cursor Agent CLI",
        executable="cursor-agent",
        argv=(
            "-p",
            "{prompt}",
            "--output-format",
            "stream-json",
            "--sandbox",
            "enabled",
            "--trust",
            "--workspace",
            "{workdir}",
            "--model",
            "{model}",
        ),
        default_model=None,
        models=_CURSOR_AGENT_MODELS,
        json_lines=True,
        env_builder=staff_git_identity_env,
        notes=(
            "Cursor subscription; Grok models (grok-4.7-*, cursor-grok-4.6-*) are reached here, no separate xAI plan. "
            "Commands run inside Cursor's sandbox instead of --force (#1586); --trust only answers the "
            "workspace-trust prompt for the run's own worktree."
        ),
    ),
    "grok": ProviderAdapter(
        provider_id="grok",
        label="Grok CLI",
        executable="grok",
        argv=_UNATTENDED_GROK,
        json_lines=True,
        notes=(
            "Standalone Grok Build CLI registry row `grok_cli` (#4130), distinct from the "
            "Cursor-hosted Grok models under `cursor-agent`. Launch flags (`--allow`/`--deny`/"
            "`--permission-mode dontAsk`/`--cwd`) are mapped to Grok Build CLI 1.0.77; not "
            "yet verified against a real `grok` binary — never `--yolo`/`--always-approve` "
            "(permission bypass, #1586). Has no confirmed read-only chat flag yet, so chat "
            "turns raise ChatReadOnlyUnsupportedError rather than guess one; not in the "
            "default failover chain (config/provider_failover.json) until auth health (#4132) "
            "and usage tracking (#4133) land — opt in per role via `providers:` meanwhile."
        ),
    ),
    "qwen": ProviderAdapter(
        provider_id="qwen",
        label="Qwen Code CLI",
        executable="qwen",
        argv=(
            "--auth-type",
            "openai",
            "--output-format",
            "stream-json",
            "--approval-mode",
            "yolo",
            "--channel",
            "CI",
            "--model",
            "{model}",
            "{prompt}",
        ),
        default_model=QWEN_DEFAULT_MODEL,
        models=(
            "qwen3.8-flash",
            "qwen3.8-max",
            "qwen3.7-plus",
            "qwen3.7-max",
            "qwen3.6-flash",
            "qwen4-max-preview",
        ),
        json_lines=True,
        installed_override=qwen_available,
        extra_env={
            "OPENAI_BASE_URL": QWEN_TOKEN_PLAN_BASE_URL,
            "OPENAI_MODEL": QWEN_DEFAULT_MODEL,
        },
        env_builder=qwen_api_key_env,
        notes=(
            "QwenCloud Token Plan subscription via OpenAI-compatible endpoint; never `--yolo`/`-y` "
            "(#1586). Token Plan key is injected only into the child env as OPENAI_API_KEY."
        ),
    ),
    "subq": ProviderAdapter(
        provider_id="subq",
        label="SubQ (prepaid OpenAI-compatible API)",
        executable="codex",
        argv=(*_UNATTENDED_CODEX, "--model", "{model}", "{prompt}"),
        default_model=SUBQ_DEFAULT_MODEL,
        json_lines=True,
        installed_override=subq_available,
        env_builder=subq_environment,
        notes=(
            "Prepaid SubQ balance reached through the Codex CLI's OpenAI-compatible transport "
            "(SUBQ_BASE_URL/SUBQ_API_KEY -> OPENAI_BASE_URL/OPENAI_API_KEY). Not in any "
            "subscription failover chain; spend is gated by config/staff_prepaid_allowlist.json (#4991)."
        ),
    ),
    "ollama": ProviderAdapter(
        provider_id="ollama",
        label="Ollama models via Codex",
        executable="codex",
        argv=(
            *_UNATTENDED_CODEX,
            "--oss",
            "--local-provider",
            "ollama",
            "--model",
            "{model}",
            "{prompt}",
        ),
        json_lines=True,
        chat_json_lines=True,
        default_model=ollama_env.DEFAULT_OLLAMA_MODEL,
        env_builder=ollama_env.codex_ollama_env,
        lease_as="local",  # RM has no per-harness id for local models
        notes="Ollama (local or :cloud) models inside the Codex agent so they can edit, commit and open PRs.",
    ),
    "claude-ollama": ProviderAdapter(
        provider_id="claude-ollama",
        label="Ollama models via Claude Code",
        executable="claude",
        argv=_UNATTENDED_CLAUDE,
        default_model=ollama_env.DEFAULT_OLLAMA_MODEL,
        json_lines=True,
        env_builder=ollama_env.claude_ollama_env,
        lease_as="local",  # RM has no per-harness id for local models
        notes="Claude Code against Ollama's Anthropic-compatible API; never touches the Claude seat's credentials.",
    ),
}


def get_adapter(provider_id: str) -> ProviderAdapter:
    """Return an adapter by legacy or canonical id, preferring the primary launch path."""
    if provider_id in ADAPTERS:
        return ADAPTERS[provider_id]
    canonical_id = canonical_provider_id(provider_id)
    return next(adapter for key, adapter in ADAPTERS.items() if canonical_provider_id(key) == canonical_id)


def available_providers() -> dict[str, bool]:
    """Map provider id → whether its executable is on PATH on this node."""
    return {pid: adapter.installed() for pid, adapter in ADAPTERS.items()}


def unattended_providers() -> dict[str, bool]:
    """Map provider id → whether the adapter can run unattended without a bypass (#1586, #1697)."""
    return {pid: bool(getattr(adapter, "unattended", True)) for pid, adapter in ADAPTERS.items()}


def chat_only_providers() -> list[str]:
    """Provider ids that are chat-only and cannot run unattended (#1586, #1697)."""
    return sorted(pid for pid, adapter in ADAPTERS.items() if not getattr(adapter, "unattended", True))
