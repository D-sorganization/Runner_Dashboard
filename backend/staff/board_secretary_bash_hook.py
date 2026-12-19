"""Bash PreToolUse hook for scoped-shell launches: board-secretary (#4656) and librarian.

Claude allow-list prefixes accept any suffix, so ``pytest … -p plugin``,
``python -m scripts.board … && …``, and ``… & touch …`` match ``Bash(prefix:*)``
and still run.
``build_command`` names a settings file that points Claude at this hook and
writes that file only when the run directory already exists. The hook is the
boundary that actually refuses those commands. ``--role librarian`` applies the
Librarian curation allowlist (Alexandria PR 2); no flag keeps board-secretary.
"""

from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from staff.adapter_policies import (
    UNATTENDED_SHELL_ALLOW,
    board_secretary_archive_command_allowed,
    librarian_command_allowed,
    shell_control_operator_present,
)

_INTERPRETERS = frozenset({"python", "python3", "pytest"})
_OTHER_PREFIXES = tuple(prefix for prefix in UNATTENDED_SHELL_ALLOW if prefix not in _INTERPRETERS)
_PLAN_WORKDIR = "<workdir>"
_DEFAULT_ROLE = "board-secretary"


def _is_plan_placeholder(workdir: str | Path) -> bool:
    """True for the plan-time workdir token, which is not a directory."""
    text = str(workdir)
    return text == _PLAN_WORKDIR or Path(text).name == _PLAN_WORKDIR


def launched_command_allowed(command: str) -> bool:
    """Return whether a board-secretary Bash tool call may run.

    Pre: ``command`` is the tool command string. Post: shell syntax, including a
    background ``&``, is refused; python and pytest run only when
    :func:`board_secretary_archive_command_allowed` says so; other commands must
    match a non-interpreter unattended prefix.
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
    if parts[0] in _INTERPRETERS:
        return board_secretary_archive_command_allowed(text)
    return any(text == prefix or text.startswith(prefix + " ") for prefix in _OTHER_PREFIXES)


_ROLE_GATES: dict[str, Callable[[str], bool]] = {
    _DEFAULT_ROLE: launched_command_allowed,
    "librarian": librarian_command_allowed,
}


def _settings_file(workdir: str | Path, role: str) -> Path:
    if role not in _ROLE_GATES:
        raise ValueError(f"no scoped Bash hook for role {role!r}")
    return Path(workdir) / ".staff" / f"{role}-claude.json"


def launch_settings_path(workdir: str | Path, *, role: str = _DEFAULT_ROLE) -> Path:
    """Return the Claude settings path, writing it only for a real directory.

    Pre: ``workdir`` is the plan placeholder ``<workdir>`` or a run directory; ``role``
    has a gate. Post: the placeholder is never created. An existing directory receives the hook file.
    """
    path = Path(workdir)
    if _is_plan_placeholder(path) or not path.is_dir():
        return _settings_file(path, role)
    return install_launch_settings(path, role=role)


def install_launch_settings(workdir: str | Path, *, role: str = _DEFAULT_ROLE) -> Path:
    """Write the Claude settings file that hooks Bash through this module.

    Pre: ``workdir`` is an existing staff run directory, not the plan placeholder.
    Post: the file exists and its hook command names ``staff.board_secretary_bash_hook``
    (plus ``--role <role>`` for any role but board-secretary).
    """
    if _is_plan_placeholder(workdir):
        raise ValueError("refusing to create the plan placeholder workdir")
    path = _settings_file(workdir, role)
    backend = Path(__file__).resolve().parents[1]
    command = f"PYTHONPATH={shlex.quote(str(backend))} {shlex.quote(sys.executable)} -m staff.board_secretary_bash_hook"
    if role != _DEFAULT_ROLE:
        command += f" --role {shlex.quote(role)}"
    payload = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [{"type": "command", "command": command}],
                }
            ]
        }
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _command_from_payload(raw: str) -> str:
    try:
        body = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return ""
    if not isinstance(body, dict):
        return ""
    tool_input = body.get("tool_input")
    if isinstance(tool_input, dict):
        return str(tool_input.get("command") or tool_input.get("cmd") or "")
    return str(body.get("command") or "")


def main(argv: Sequence[str] | None = None) -> int:
    """Exit 0 when the Bash command is allowed, 2 when Claude must block it.

    Pre: ``argv`` is empty or ``["--role", <role with a gate>]``. Post: an unknown
    role or malformed argv refuses every command (exit 2).
    """
    args = list(sys.argv[1:] if argv is None else argv)
    role = args[1] if len(args) == 2 and args[0] == "--role" else (_DEFAULT_ROLE if not args else "")
    gate = _ROLE_GATES.get(role)
    command = _command_from_payload(sys.stdin.read())
    if gate is not None and gate(command):
        return 0
    sys.stderr.write(f"{role or 'unknown-role'} bash hook refused the command\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
