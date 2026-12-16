"""Permission policies, tool allow-lists, and read-only flags for provider adapters (#1484, #1586, #1595).

Extracted from staff.adapters to keep file lengths within the 500-line budget.
Contains the shared shell allow/deny lists, permission bypass constants, and policy generators.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PureWindowsPath
from typing import Any

# ── Read-only chat turns (#1484) ────────────────────────────────────────────
# Provider-neutral read-only tool vocabulary for ``chat.read_only_tools`` in role
# files, mapped to Claude Code tool names. One table serves the adapter and the
# role validator (DRY). Anything not listed here is not read-only by definition.
CHAT_READ_ONLY_TOOLS: dict[str, tuple[str, ...]] = {
    "view_file": ("Read",),
    "search_code": ("Grep", "Glob"),
    "list_files": ("Glob",),
    "web_fetch": ("WebFetch",),
    "web_search": ("WebSearch",),
}
# Always denied on Claude chat turns, whatever the host's settings allow.
CLAUDE_WRITE_TOOLS: tuple[str, ...] = ("Edit", "Write", "MultiEdit", "NotebookEdit")
# The explicit read-only flag each chat-capable provider gets on every turn.
_CHAT_READ_ONLY_FLAGS: dict[str, tuple[str, ...]] = {
    "claude": ("--permission-mode", "default"),
    "claude-ollama": ("--permission-mode", "default"),
    "anthropic-api": ("--permission-mode", "default"),
    "deepseek-api": ("--permission-mode", "default"),
    "codex": ("--sandbox", "read-only"),
    "ollama": ("--sandbox", "read-only"),
    "antigravity": ("--mode", "plan"),
    "gemini": ("--approval-mode", "plan"),
    "qwen": ("--approval-mode", "plan"),
    "cursor-agent": ("--mode", "ask"),
}
# Flags and flag values that switch a CLI's permission checks off. No staff argv,
# unattended or chat, may contain one (#1586).
PERMISSION_BYPASS_FLAGS = frozenset(
    {
        "--dangerously-bypass-approvals-and-sandbox",
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "bypassPermissions",
        "danger-full-access",
        "--force",
        "--yolo",
        "yolo",
    }
)
# Chat turns are read-only, so they also never trust a workspace or auto-confirm.
_CHAT_BYPASS_FLAGS = PERMISSION_BYPASS_FLAGS | {"--trust", "-y"}
# The flag each provider CLI uses to state its permission posture. Every
# unattended launch carries exactly one; a template edit that drops it must fail
# at build time, not as an interactive prompt on a remote node (#4783).
PERMISSION_GATE_FLAGS: tuple[str, ...] = ("--permission-mode", "--sandbox", "--mode", "--approval-mode")


def unattended_argv_bypass_flags(provider_id: str, argv: Sequence[str]) -> frozenset[str]:
    """#1586 bypass tokens in an unattended launch argv, with provider-specific carve-outs.

    Post: a token is reported unless it is the value Qwen's ``--approval-mode``
    takes. Qwen names headless edits ``--approval-mode yolo``; its separate
    ``--yolo`` flag bypasses permissions outright, so a carve-out that ignored
    position would hide it for the one provider that has that flag (#4783).
    """
    tokens = list(argv)
    found: set[str] = set()
    for index, token in enumerate(tokens):
        if token not in PERMISSION_BYPASS_FLAGS:
            continue
        if provider_id == "qwen" and token == "yolo" and tokens[index - 1 : index] == ["--approval-mode"]:
            continue
        found.add(token)
    return frozenset(found)


# ── Unattended runs (#1586) ─────────────────────────────────────────────────
# Shell command prefixes an unattended run may execute without a prompt. One
# table, rendered per provider (Claude tool rules, Gemini policy). Playbooks use
# curl for the local dashboard API and `git push --force-with-lease` on their
# own branches, so neither is denied here.
UNATTENDED_SHELL_ALLOW: tuple[str, ...] = (
    "git",
    "gh",
    "python",
    "python3",
    "pytest",
    "ruff",
    "black",
    "mypy",
    "pre-commit",
    "uv",
    "pip",
    "npm",
    "npx",
    "node",
    "tsc",
    "make",
    "curl",
    "ls",
    "cat",
    "head",
    "tail",
    "grep",
    "rg",
    "find",
    "wc",
    "sort",
    "diff",
    "mkdir",
    "cp",
    "mv",
    "echo",
    "sed",
    "jq",
)
# Always refused, whatever the allow-list says.
UNATTENDED_SHELL_DENY: tuple[str, ...] = (
    "sudo",
    "su",
    "gh repo delete",
    "gh secret",
    "gh auth",
    "gh pr merge --admin",
    "systemctl",
    "shutdown",
    "reboot",
)
# Claude tools an unattended run may use besides the allow-listed shell commands.
_CLAUDE_UNATTENDED_TOOLS: tuple[str, ...] = (
    "Read",
    "Grep",
    "Glob",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "TodoWrite",
    "Task",
    "WebFetch",
    "WebSearch",
)


class ChatReadOnlyUnsupportedError(RuntimeError):
    """The provider has no known read-only mode, so a chat turn must not run on it."""


class UnattendedUnsupportedError(RuntimeError):
    """The provider cannot run unattended without bypassing its permissions (#1586)."""


def claude_unattended_tools() -> tuple[str, str]:
    """``(--allowedTools, --disallowedTools)`` values for an unattended Claude run.

    Post: every shell rule is a ``Bash(<prefix>:*)`` rule; the bare ``Bash`` tool
    is never allowed, so an unlisted command is refused, not prompted.
    """
    allowed = [*_CLAUDE_UNATTENDED_TOOLS, *(f"Bash({cmd}:*)" for cmd in UNATTENDED_SHELL_ALLOW)]
    denied = [f"Bash({cmd}:*)" for cmd in UNATTENDED_SHELL_DENY]
    return ",".join(allowed), ",".join(denied)


# Board-secretary keeps host_shell false. Claude dontAsk therefore only receives
# these archive-validator prefixes, not Bash(python:*) / Bash(pytest:*) (#4656).
_BOARD_SECRETARY_BROAD_BASH = frozenset({"Bash(python:*)", "Bash(python3:*)", "Bash(pytest:*)"})
_BOARD_SECRETARY_PYTHON_PREFIXES: tuple[str, ...] = (
    "python -m scripts.board",
    "python3 -m scripts.board",
)
_BOARD_SECRETARY_PYTEST_EXACT: tuple[str, ...] = tuple(
    command
    for path in (
        "tests/test_board_meeting_init.py",
        "tests/test_library_inventory.py",
        "tests/test_board_proposals.py",
        "tests/test_board_proposal_decisions.py",
        "scripts/board",
        "scripts/board/validate_library_inventory.py",
        "tests/scripts/board",
    )
    for command in (f"pytest {path}", f"pytest {path} -q")
)
_PYTEST_FLAGS = frozenset({"-q", "-qq", "--tb=short", "--tb=line", "--tb=no"})
_BOARD_ARCHIVE_PYTEST_PATHS: tuple[str, ...] = (
    "tests/test_board_meeting_init.py",
    "tests/test_library_inventory.py",
    "tests/test_board_proposals.py",
    "tests/test_board_proposal_decisions.py",
    "scripts/board/",
    "tests/scripts/board/",
)
# ``&`` is included on its own. shlex treats a background operator as an ordinary
# token, so ``python -m scripts.board … & touch …`` would otherwise pass the
# first-three-token python check (#4656).
_SHELL_META = ("&&", "||", "&", ";", "|", "`", "$(", "\n", ">", "<")


def shell_control_operator_present(command: str) -> bool:
    """True when ``command`` contains a shell control operator.

    Pre: ``command`` is the raw tool string, not an argv list. Post: a single
    background ``&`` counts, including when it is glued to the previous token.
    """
    return any(meta in command for meta in _SHELL_META)


def claude_board_secretary_tools() -> tuple[str, str]:
    """Claude allow/deny for board-secretary. Pytest rules are exact; no ``:*`` suffix.

    Pre: shared unattended lists are the baseline. Post: blanket python/pytest rules
    are gone, ``python -m scripts.board`` stays a prefix, and bare ``Bash`` is absent.
    """
    allowed, denied = claude_unattended_tools()
    kept = [entry for entry in allowed.split(",") if entry not in _BOARD_SECRETARY_BROAD_BASH]
    kept.extend(f"Bash({prefix}:*)" for prefix in _BOARD_SECRETARY_PYTHON_PREFIXES)
    kept.extend(f"Bash({command})" for command in _BOARD_SECRETARY_PYTEST_EXACT)
    return ",".join(kept), denied


def board_secretary_launch_kwargs(role: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Pass ``role`` into ``build_command`` only for a scoped-shell role.

    Pre: ``kwargs`` is the existing launch mapping. Post: board-secretary (#4656) and
    librarian (Alexandria PR 2) gain ``role``; other roles are unchanged so older
    ``build_command`` signatures keep working.
    """
    merged = dict(kwargs)
    name = str(getattr(role, "name", role) or "")
    if name in SCOPED_SHELL_ROLES:
        merged["role"] = name
    return merged


def board_secretary_archive_command_allowed(command: str) -> bool:
    """True only for ``python -m scripts.board.*`` or pytest on the archive validator.

    Pre: ``command`` is one argv line, not a shell script. Post: compound commands,
    background ``&``, ``python -c``, and pytest paths outside the board archive
    return False.
    """
    text = command.strip()
    if not text or shell_control_operator_present(text):
        return False
    try:
        parts = shlex.split(text, posix=True)
    except ValueError:
        return False
    if not parts:
        return False
    executable = parts[0]
    if executable in {"python", "python3"}:
        return (
            len(parts) >= 3
            and parts[1] == "-m"
            and (parts[2] == "scripts.board" or parts[2].startswith("scripts.board."))
        )
    if executable == "pytest":
        flags = [arg for arg in parts[1:] if arg.startswith("-")]
        positional = [arg for arg in parts[1:] if not arg.startswith("-")]
        if not positional or any(flag not in _PYTEST_FLAGS for flag in flags):
            return False
        return all(
            any(path == allowed or path.startswith(allowed) for allowed in _BOARD_ARCHIVE_PYTEST_PATHS)
            for path in positional
        )
    return False


# ── Librarian scoped curation shell (Alexandria PR 2) ───────────────────────
# Librarian keeps host_shell false. Its weekly pass may only validate the library
# inventory, branch and push with git, open or inspect PRs with ``gh pr``, and run
# ``pre_pr``. Each subcommand lists the options it may take; anything else
# (``--output``, ``--ext-diff``, ``--upload-pack``, ``--no-verify``, ``-f``,
# ``--repo``, abbreviations, combined short flags) is refused, as is curl.
_LIBRARIAN_OPTIONS: Mapping[tuple[str, ...], frozenset[str]] = {
    ("python", "-m", "scripts.board.validate_library_inventory"): frozenset({"--inventory"}),
    ("python3", "-m", "scripts.board.validate_library_inventory"): frozenset({"--inventory"}),
    ("python", "-m", "scripts.pre_pr"): frozenset(),
    ("python3", "-m", "scripts.pre_pr"): frozenset(),
    ("git", "status"): frozenset({"--short", "--porcelain", "-s", "-b"}),
    ("git", "diff"): frozenset({"--stat", "--name-only", "--name-status", "--cached", "--staged"}),
    ("git", "log"): frozenset({"--oneline", "--stat", "-n"}),
    ("git", "show"): frozenset({"--stat", "--name-only"}),
    ("git", "rev-parse"): frozenset({"--abbrev-ref", "--short", "--show-toplevel"}),
    ("git", "fetch"): frozenset(),
    ("git", "checkout", "-b"): frozenset(),
    ("git", "switch", "-c"): frozenset(),
    ("git", "add"): frozenset(),
    ("git", "commit"): frozenset({"-m", "--message"}),
    ("git", "push"): frozenset({"-u", "--set-upstream"}),
    ("gh", "pr", "create"): frozenset({"--base", "--head", "--title", "--body-file", "-B", "-H", "-t", "-F"}),
    ("gh", "pr", "view"): frozenset({"--json", "--comments"}),
    ("gh", "pr", "list"): frozenset({"--author", "--state", "--limit", "--head", "--base", "--json", "-A", "-s", "-L"}),
    ("gh", "pr", "checks"): frozenset(),
}
LIBRARIAN_SHELL_PREFIXES: tuple[str, ...] = tuple(" ".join(prefix) for prefix in _LIBRARIAN_OPTIONS)
# The shared unattended tools minus outbound web access: Librarian curates local files.
_CLAUDE_LIBRARIAN_TOOLS: tuple[str, ...] = tuple(
    tool for tool in _CLAUDE_UNATTENDED_TOOLS if tool not in ("WebFetch", "WebSearch")
)
# Files whose edit would change what an allow-listed command executes (validators,
# hooks, git and Claude config). Write tools are denied there.
_LIBRARIAN_PROTECTED_PATHS: tuple[str, ...] = (
    "scripts/**",
    "**/*.py",
    "**/*.pth",
    ".git/**",
    ".githooks/**",
    ".claude/**",
    ".staff/**",
    ".pre-commit-config.yaml",
    "pyproject.toml",
    "setup.cfg",
)


# Librarian runs branch as ``staff/librarian-<issue>-<hex>`` (runner_planning); its git
# writes may only name such a branch on ``origin``, never main, a refspec, or a glob.
_LIBRARIAN_BRANCH = re.compile(r"staff/librarian[-/][A-Za-z0-9._/-]+")
# Characters a shell may still expand after shlex parsing: brace, glob, tilde, escape.
_LIBRARIAN_EXPANSION_CHARS = frozenset("${}*?[]~\\")


def _librarian_branch(token: str) -> bool:
    return _LIBRARIAN_BRANCH.fullmatch(token) is not None and ".." not in token


def _librarian_positionals_ok(prefix: tuple[str, ...], positional: list[str]) -> bool:
    """Ref shapes for git writes: ``origin`` then one Librarian branch (or ``main`` for fetch)."""
    sub = prefix[1]
    if sub == "fetch":
        return positional[:1] == ["origin"] and all(ref == "main" for ref in positional[1:2]) and len(positional) <= 2
    if sub == "push":
        branch = positional[1].removeprefix("HEAD:") if len(positional) == 2 else ""
        return positional[:1] == ["origin"] and _librarian_branch(branch)
    if sub in ("checkout", "switch"):
        start_ok = positional[1:] in ([], ["origin/main"])
        return 1 <= len(positional) <= 2 and _librarian_branch(positional[0]) and start_ok
    return True


def _inside_worktree(path: str) -> bool:
    """A relative path with no ``..`` and no drive, on POSIX and Windows hosts alike."""
    win = PureWindowsPath(path)
    return not (path.startswith(("/", "\\")) or win.drive or ".." in win.parts)


def librarian_command_allowed(command: str) -> bool:
    """True only for one Librarian curation command.

    Pre: ``command`` is the raw Bash tool string. Post: True only when the leading
    tokens are exactly a :data:`LIBRARIAN_SHELL_PREFIXES` entry, every option is in
    that subcommand's allowlist, there is no shell syntax or expansion character, git
    writes name only ``origin`` and a ``staff/librarian`` branch (never ``main``), and
    a ``gh pr create`` body file stays inside the worktree.
    """
    text = command.strip()
    if not text or _LIBRARIAN_EXPANSION_CHARS & set(text) or shell_control_operator_present(text):
        return False
    try:
        parts = shlex.split(text, posix=True)
    except ValueError:
        return False
    prefix = next((pre for pre in _LIBRARIAN_OPTIONS if tuple(parts[: len(pre)]) == pre), None)
    if prefix is None:
        return False
    rest = parts[len(prefix) :]
    # Options match exactly: ``--opt=value`` and combined short flags are refused.
    if any(arg.startswith("-") and arg not in _LIBRARIAN_OPTIONS[prefix] for arg in rest):
        return False
    if prefix[0] == "git" and not _librarian_positionals_ok(prefix, [a for a in rest if not a.startswith("-")]):
        return False
    if prefix == ("gh", "pr", "create"):
        flags = [i for i, arg in enumerate(rest) if arg in ("--body-file", "-F")]
        return all(i + 1 < len(rest) and _inside_worktree(rest[i + 1]) for i in flags)
    return True


def claude_librarian_tools() -> tuple[str, str]:
    """Claude allow/deny for librarian: scoped curation prefixes, no bare shell or web.

    Post: no ``Bash``, ``Bash(git:*)``, ``Bash(gh:*)``, ``Bash(python:*)`` or
    ``Bash(curl:*)`` allow rule; curl and wget are denied outright, and write tools
    are denied on :data:`_LIBRARIAN_PROTECTED_PATHS`. The settings hook applies
    :func:`librarian_command_allowed` to what the prefixes admit.
    """
    _allowed, shared_denied = claude_unattended_tools()
    allowed = [*_CLAUDE_LIBRARIAN_TOOLS, *(f"Bash({prefix}:*)" for prefix in LIBRARIAN_SHELL_PREFIXES)]
    protected = [f"{tool}({path})" for tool in CLAUDE_WRITE_TOOLS for path in _LIBRARIAN_PROTECTED_PATHS]
    denied = [*shared_denied.split(","), "Bash(curl:*)", "Bash(wget:*)", "WebFetch", "WebSearch", *protected]
    return ",".join(allowed), ",".join(denied)


# Roles whose unattended Claude launch swaps the shared shell list for a scoped one.
# A fail-closed role refuses a provider that cannot apply the scoped list and hook.
SCOPED_SHELL_FAIL_CLOSED_ROLES = frozenset({"librarian"})
SCOPED_SHELL_ROLES: Mapping[str, Callable[[], tuple[str, str]]] = {
    "board-secretary": claude_board_secretary_tools,
    "librarian": claude_librarian_tools,
}


# ── Code-read-only unattended runs (#1659) ──────────────────────────────────
READ_ONLY_RUN_SHELL_ALLOW: tuple[str, ...] = (
    "gh pr view",
    "gh pr list",
    "gh pr checks",
    "gh pr diff",
    "gh issue view",
    "gh issue list",
    "gh run view",
    "gh run list",
    "gh search",
    "git log",
    "git show",
    "git diff",
    "git status",
    "git branch --list",
    "git rev-parse",
    "git ls-files",
    "curl -s http://127.0.0.1:8321/api/",
    "ls",
    "cat",
    "head",
    "tail",
    "grep",
    "rg",
    "wc",
    "sort",
    "jq",
)
READ_ONLY_RUN_SHELL_DENY: tuple[str, ...] = UNATTENDED_SHELL_DENY + (
    "git push",
    "git commit",
    "gh pr create",
    "gh pr merge",
    "gh pr edit",
    "gh issue create",
    "gh issue edit",
    "gh issue close",
    "gh issue comment",
    "gh pr comment",
    "gh release",
    "gh api",
)
_CLAUDE_READ_ONLY_RUN_TOOLS = ("Read", "Grep", "Glob", "TodoWrite", "WebFetch", "WebSearch")
READ_ONLY_RUN_PROVIDERS: frozenset[str] = frozenset({"claude", "antigravity", "codex"})


def grok_unattended_flags() -> tuple[str, str]:
    """``(--allow, --deny)`` values for an unattended standalone Grok CLI run (#4131).

    The Grok Build CLI's own ``--allow``/``--deny`` syntax is not yet confirmed against a
    real ``grok`` binary (its docs only mention the flags generically); this reuses the
    shared shell allow/deny prefixes as comma-separated values rather than guess a
    Grok-specific vocabulary. Never ``--yolo``/``--always-approve``, which bypass
    permissions outright and are banned fleet-wide (#1586).
    """
    return ",".join(UNATTENDED_SHELL_ALLOW), ",".join(UNATTENDED_SHELL_DENY)


def antigravity_permissions(
    read_only: bool = False,
    *,
    workdir: Path | None = None,
    gitdir: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Render agy shell command permissions and optionally merge them into settings.

    Existing settings and permission entries are retained. When ``workdir`` is
    provided, both the configured agy home and worktree settings are prepared;
    ``gitdir`` additionally excludes the generated ``.gemini`` directory.
    """
    allow_commands = READ_ONLY_RUN_SHELL_ALLOW if read_only else UNATTENDED_SHELL_ALLOW
    deny_commands = READ_ONLY_RUN_SHELL_DENY if read_only else UNATTENDED_SHELL_DENY
    allow = list(
        dict.fromkeys(
            rule
            for prefix in allow_commands
            for rule in (f"command({prefix}*)", f"command({prefix})", f"command({prefix} *)")
        )
    )
    deny = list(
        dict.fromkeys(
            rule
            for prefix in deny_commands
            for rule in (f"command({prefix}*)", f"command({prefix})", f"command({prefix} *)")
        )
    )

    if workdir is not None:
        from staff.cli_oauth_session import resolve_antigravity_home

        agy_home = resolve_antigravity_home()
        for settings_path in (
            agy_home / "settings.json",
            agy_home / "antigravity-cli" / "settings.json",
            workdir / ".gemini" / "settings.json",
        ):
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                settings = {}
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"cannot read Antigravity settings {settings_path}: {exc}") from exc
            if not isinstance(settings, dict):
                raise ValueError(f"Antigravity settings must be a JSON object: {settings_path}")
            permissions = settings.setdefault("permissions", {})
            if not isinstance(permissions, dict):
                raise ValueError(f"Antigravity permissions must be a JSON object: {settings_path}")
            for key, rules in (("allow", allow), ("deny", deny)):
                current = permissions.setdefault(key, [])
                if not isinstance(current, list) or not all(isinstance(item, str) for item in current):
                    raise ValueError(f"Antigravity permissions.{key} must be a string list: {settings_path}")
                permissions[key] = list(dict.fromkeys([*current, *rules]))
            trusted = settings.setdefault("trustedWorkspaces", [])
            if isinstance(trusted, list):
                for p_str in (str(workdir), str(workdir.parent)):
                    if p_str not in trusted:
                        trusted.append(p_str)
            settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

        if gitdir is not None:
            exclude = gitdir / "info" / "exclude"
            exclude.parent.mkdir(parents=True, exist_ok=True)
            existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            if ".gemini/" not in existing.splitlines():
                separator = "" if not existing or existing.endswith("\n") else "\n"
                exclude.write_text(existing + separator + ".gemini/\n", encoding="utf-8")
    return allow, deny


def claude_read_only_run_tools() -> tuple[str, str]:
    """Tool allowlist and denylist for code-read-only unattended Claude runs (#1659).

    Uses an explicit allowlist for shell commands and tools. Note that the curl
    rule is limited to the local dashboard, whose own auth and the run token's scopes
    are the backstop for non-GET methods.

    Post: no write tool in CLAUDE_WRITE_TOOLS is allowed; no bare git/gh/curl rule is allowed.
    """
    allowed = [*_CLAUDE_READ_ONLY_RUN_TOOLS, *(f"Bash({cmd}:*)" for cmd in READ_ONLY_RUN_SHELL_ALLOW)]
    denied = [*CLAUDE_WRITE_TOOLS, *(f"Bash({cmd}:*)" for cmd in READ_ONLY_RUN_SHELL_DENY)]
    assert not any(tool in allowed for tool in CLAUDE_WRITE_TOOLS), "no write tool allowed"  # noqa: S101
    assert not any(rule in allowed for rule in ("Bash(git:*)", "Bash(gh:*)", "Bash(curl:*)")), (  # noqa: S101
        "no bare git/gh/curl rule allowed"
    )
    return ",".join(allowed), ",".join(denied)


def _toml_list(items: Sequence[str]) -> str:
    return "[" + ", ".join(json.dumps(item) for item in items) + "]"


def gemini_policy_toml() -> str:
    """Gemini CLI policy for unattended runs: allow the shared list, deny above it.

    Headless Gemini treats anything that would ask as a deny, so commands on
    neither list are refused.
    """
    return (
        "# Generated by Runner_Dashboard backend/staff/adapters.py (#1586). Do not edit.\n"
        "[[rule]]\n"
        'toolName = "run_shell_command"\n'
        f"commandPrefix = {_toml_list(UNATTENDED_SHELL_ALLOW)}\n"
        'decision = "allow"\n'
        "priority = 100\n\n"
        "[[rule]]\n"
        'toolName = "run_shell_command"\n'
        f"commandPrefix = {_toml_list(UNATTENDED_SHELL_DENY)}\n"
        'decision = "deny"\n'
        "priority = 200\n"
    )


def claude_allowed_tools(read_only_tools: Sequence[str]) -> list[str]:
    """Map provider-neutral read-only tool names to Claude tool names, in order.

    Pre: every name is a key of :data:`CHAT_READ_ONLY_TOOLS` (``ValueError`` otherwise).
    Post: no duplicates; never contains a :data:`CLAUDE_WRITE_TOOLS` entry.
    """
    unknown = [name for name in read_only_tools if name not in CHAT_READ_ONLY_TOOLS]
    if unknown:
        raise ValueError(f"not read-only chat tools: {unknown}; known: {sorted(CHAT_READ_ONLY_TOOLS)}")
    out: list[str] = []
    for name in read_only_tools:
        out.extend(tool for tool in CHAT_READ_ONLY_TOOLS[name] if tool not in out)
    return out


_CAMEL_USAGE = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "cacheReadTokens": "cache_read_input_tokens",
    "cacheWriteTokens": "cache_creation_input_tokens",
}


def _extract_text(raw: dict[str, Any]) -> str:
    """Best-effort human text from a stream-json event (claude/agy/codex shapes)."""
    if isinstance(raw.get("item"), dict):  # codex --json: only agent messages are answers
        item = raw["item"]
        return str(item.get("text") or "") if item.get("type") == "agent_message" else ""
    for key in (
        "result",
        "text",
        "message",
        "content",
        "output",
        "response",
        "delta",
    ):  # agy: response, claude: delta
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, dict):
            inner = _extract_text(val)
            if inner:
                return inner
        if isinstance(val, list):
            parts = [p.get("text", "") for p in val if isinstance(p, dict) and p.get("type") == "text"]
            joined = "\n".join(p for p in parts if p)
            if joined.strip():
                return joined
    return ""


def _extract_usage(raw: dict[str, Any]) -> dict[str, Any]:
    """Pull token/cost accounting out of a final event when present."""
    usage: dict[str, Any] = {}
    src = raw.get("usage")
    nested = raw.get("result")
    if not isinstance(src, dict) and isinstance(nested, dict):
        src = nested.get("usage")  # agy reports usage inside the result event
    if isinstance(src, dict):
        token_keys = (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "total_tokens",
        )
        for key in token_keys:
            if isinstance(src.get(key), int | float):
                usage[key] = src[key]
        for camel, snake in _CAMEL_USAGE.items():  # cursor-agent reports camelCase
            if snake not in usage and isinstance(src.get(camel), int | float):
                usage[snake] = src[camel]
    for key in ("total_cost_usd", "cost_usd"):
        if isinstance(raw.get(key), int | float):
            usage["cost_usd"] = float(raw[key])
    return usage
