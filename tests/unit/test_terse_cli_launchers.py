"""Tests for terse CLI launcher token-economy and output contracts."""

import re
from pathlib import Path

from private_topology_guard import scan_text_line

LAUNCHERS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "launchers"
ALL_LAUNCHERS = (
    "launch-claude-sub-lane.ps1",
    "launch-claude-api-lane.ps1",
    "launch-qwen-lane.ps1",
    "launch-grok-lane.ps1",
    "launch-codex-lane.ps1",
    "launch-agy-lane.ps1",
    "launch-ollama-cloud-lane.ps1",
    "launch-muse-lane.ps1",
)
TERSE_CONTRACT = "No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT:"
SESSION_ID_WITH_HOST_VAR = re.compile(r'^\$(?:sid|SessionId)\s*=\s*"[^"]*\$host', re.IGNORECASE | re.MULTILINE)


def test_all_launchers_enforce_terse_output_contract() -> None:
    """Every headless CLI launcher must embed the universal terse output contract."""
    for name in ALL_LAUNCHERS:
        path = LAUNCHERS_DIR / name
        assert path.is_file(), f"Missing launcher {path}"
        text = path.read_text(encoding="utf-8")
        assert TERSE_CONTRACT in text, f"{name} missing terse output contract"


def test_claude_launchers_default_to_medium_effort() -> None:
    """Claude sub and API launchers must default to --effort medium while keeping Effort configurable."""
    for name in ("launch-claude-sub-lane.ps1", "launch-claude-api-lane.ps1"):
        text = (LAUNCHERS_DIR / name).read_text(encoding="utf-8")
        assert '[string]$Effort = "medium"' in text, f"{name} missing Effort=medium default"
        assert "--effort '$Effort'" in text, f"{name} missing --effort flag"
        assert "--append-system-prompt" in text, f"{name} missing --append-system-prompt"


def test_qwen_launcher_uses_append_system_prompt() -> None:
    """Qwen launcher must pass the terse contract via --append-system-prompt."""
    text = (LAUNCHERS_DIR / "launch-qwen-lane.ps1").read_text(encoding="utf-8")
    assert "--append-system-prompt" in text


def test_grok_launcher_uses_utf8_and_filters_thinking_deltas() -> None:
    """Grok launcher must avoid UTF-16 *>> bloat and drop raw thinking delta lines."""
    text = (LAUNCHERS_DIR / "launch-grok-lane.ps1").read_text(encoding="utf-8")
    assert "*>>" not in text
    assert "-Encoding utf8" in text
    assert '"type":"thinking","subtype":"delta"' in text


def test_launchers_do_not_ship_private_fleet_topology() -> None:
    """Host tags come from the environment, never from a hostname tracked in git."""
    for name in ALL_LAUNCHERS:
        text = (LAUNCHERS_DIR / name).read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            findings = scan_text_line(line)
            assert not findings, f"{name}:{lineno} ships private topology: {findings}"
        assert "COMPUTERNAME" in text, f"{name} must derive its host tag from $env:COMPUTERNAME"
        assert SESSION_ID_WITH_HOST_VAR.search(text), f"{name} must interpolate its host tag into the session id"
