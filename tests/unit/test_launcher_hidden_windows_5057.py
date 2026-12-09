"""#5057: Contract tests enforcing detached hidden-window startup for all CLI launchers.

Every ``scripts/launchers/launch-*-lane.ps1`` script must spawn its runner
process detached via ``Win32_Process`` ``Create`` with
``Win32_ProcessStartup`` (``ShowWindow = [uint16]0``) and
``-WindowStyle Hidden`` so no visible ``cmd.exe`` or ``WindowsTerminal``
windows pop up on desktop hosts.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

LAUNCHERS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "launchers"
EXPECTED_LAUNCHERS = (
    "launch-agy-lane.ps1",
    "launch-claude-api-lane.ps1",
    "launch-claude-sub-lane.ps1",
    "launch-codex-lane.ps1",
    "launch-grok-lane.ps1",
    "launch-muse-lane.ps1",
    "launch-ollama-cloud-lane.ps1",
    "launch-qwen-lane.ps1",
    "launch-subq-lane.ps1",
)
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


def _all_launcher_paths() -> list[Path]:
    discovered = sorted(LAUNCHERS_DIR.glob("launch-*-lane.ps1"))
    expected = [LAUNCHERS_DIR / name for name in EXPECTED_LAUNCHERS]
    for path in expected:
        assert path.is_file(), f"Missing expected launcher {path.name} (#5057)"
    return sorted(set(discovered) | set(expected))


def test_every_launcher_enforces_detached_hidden_window_startup() -> None:
    """Every launch-*-lane.ps1 must use Win32_ProcessStartup ShowWindow=0 and -WindowStyle Hidden."""
    for path in _all_launcher_paths():
        text = path.read_text(encoding="utf-8")
        assert "Win32_ProcessStartup" in text, f"{path.name} missing Win32_ProcessStartup"
        assert "ShowWindow = [uint16]0" in text, f"{path.name} must set ShowWindow = [uint16]0"
        assert "ProcessStartupInformation" in text, (
            f"{path.name} must pass ProcessStartupInformation to Win32_Process.Create"
        )
        assert "Win32_Process" in text and "Create" in text, f"{path.name} must spawn detached via Win32_Process.Create"
        assert "-WindowStyle Hidden" in text, f"{path.name} must pass -WindowStyle Hidden to powershell.exe"


def test_qwen_based_launchers_prefer_direct_node_over_cmd_shim() -> None:
    """SubQ and Ollama Cloud launchers should prefer node + cli-entry.js to avoid cmd.exe shims."""
    for name in ("launch-subq-lane.ps1", "launch-ollama-cloud-lane.ps1"):
        text = (LAUNCHERS_DIR / name).read_text(encoding="utf-8")
        assert "cli-entry.js" in text, f"{name} should prefer node + cli-entry.js over qwen.cmd"


def test_muse_launcher_prefers_exe_over_cmd_shim() -> None:
    """Muse launcher should probe muse.exe before muse.cmd to avoid cmd.exe shims."""
    text = (LAUNCHERS_DIR / "launch-muse-lane.ps1").read_text(encoding="utf-8")
    assert text.index("muse.exe") < text.index("muse.cmd")


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell not available on this host")
def test_subq_launcher_parses_as_powershell() -> None:
    assert POWERSHELL is not None
    launcher = LAUNCHERS_DIR / "launch-subq-lane.ps1"
    assert launcher.is_file(), f"{launcher} must exist (#5057)"
    command = (
        "$errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{launcher}', [ref]$null, [ref]$errors); "
        "if ($errors) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )
    done = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
