"""#5035: AGY WSL native-``gh`` transport pre-flight and SubQ/Ollama lane caps.

Two permanent fixes from the Dec 8 audit panel (``th_338d9f2edaf7``):

- *Native ``gh`` replaces the WSL ``powershell.exe`` pipe* (WP4): the audited
  AGY hang is a ``gh`` call routed through the Windows/WSL interop transport
  (``powershell.exe gh`` / ``gh.exe`` under ``/mnt/c``) whose piped transport
  never flushes inside a WSL session. ``launch-agy-lane.ps1`` must fail closed
  before launching ``agy`` unless a native Linux ``gh`` is resolvable, and the
  in-session ``PATH`` must keep the native-gh locations ahead of the Windows
  interop directories.
- *Lane caps raised* (SubQ exit-55 wall-time, Ollama exit-53 turn-cap buckets):
  on this host the Dec 8 Ollama Cloud sessions aborted at exactly the 15-minute
  ``--max-wall-time`` default in 5 of 27 sessions, so the version-controlled
  launcher must ship wider defaults (still caller-overridable).

The generic launcher contracts stay enforced through ``ALL_LAUNCHERS`` in
``test_terse_cli_launchers.py`` and the #5027 contracts in
``test_ollama_cloud_launcher_5027.py``.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

LAUNCHERS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "launchers"
AGY_LAUNCHER = LAUNCHERS_DIR / "launch-agy-lane.ps1"
OLLAMA_LAUNCHER = LAUNCHERS_DIR / "launch-ollama-cloud-lane.ps1"

POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


def _agy_text() -> str:
    assert AGY_LAUNCHER.is_file(), f"{AGY_LAUNCHER} must be version-controlled"
    return AGY_LAUNCHER.read_text(encoding="utf-8")


def _ollama_text() -> str:
    assert OLLAMA_LAUNCHER.is_file(), f"{OLLAMA_LAUNCHER} must be version-controlled"
    return OLLAMA_LAUNCHER.read_text(encoding="utf-8")


def test_agy_launcher_preflights_native_gh_transport() -> None:
    """The WSL session must resolve gh, print it, and reject the interop transports."""
    text = _agy_text()
    for needle in ("command -v gh", "AGY_GH_NATIVE_PREFLIGHT ", "GH_NATIVE_PREFLIGHT_FAILED"):
        assert needle in text, f"launcher bash body missing {needle!r}"
    # The interop transports are exactly what hangs; rejecting gh resolving under
    # /mnt (Windows gh.exe) and a powershell-wrapped shim is the WP4 fence.
    assert "/mnt/" in text, "the preflight must reject gh resolved under /mnt (Windows interop)"
    assert "powershell" in text.lower(), "the preflight must name the powershell-wrapped transport"


def test_agy_launcher_preflight_runs_before_agy_invocation() -> None:
    text = _agy_text()
    preflight = text.index("GH_NATIVE_PREFLIGHT_FAILED")
    agy = text.index("agy --print")
    assert preflight < agy, "the native-gh preflight must run before agy starts"


def test_agy_launcher_preflight_fails_closed_with_named_reason() -> None:
    """Exit non-zero with a visible, named transport reason in the session log."""
    text = _agy_text()
    fail_lines = [line for line in text.splitlines() if "GH_NATIVE_PREFLIGHT_FAILED" in line]
    assert fail_lines, "no fail-closed preflight failure line"
    assert any("exit 2" in line for line in fail_lines), "pre-flight failure must abort before agy runs"
    assert all("reason=" in line for line in fail_lines), "every failure line must name the transport reason"


def test_agy_launcher_keeps_native_gh_locations_first_on_wsl_path() -> None:
    """$HOME/.local/bin and /usr/local/bin must lead the WSL PATH, ahead of interop dirs."""
    text = _agy_text()
    path_lines = [line for line in text.splitlines() if "export PATH=" in line]
    assert path_lines, "the WSL session must export a PATH"
    assert "$HOME/.local/bin:/usr/local/bin:" in path_lines[0], (
        "native gh locations must lead the PATH before the Windows interop fallback"
    )


def test_agy_launcher_documents_transport_contract_in_header() -> None:
    """Doc header must name the file and the native-gh transport requirement."""
    text = _agy_text()
    header = text.splitlines()[1]  # line 1 is the PowerShell <# comment open
    assert AGY_LAUNCHER.name in header, f"header must self-identify as {AGY_LAUNCHER.name}, got: {header!r}"
    assert "native" in text[:1200].lower() and "gh" in text[:1200].lower(), (
        "header must describe the native-gh transport contract"
    )


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell not available on this host")
def test_agy_launcher_parses_as_powershell() -> None:
    assert POWERSHELL is not None
    command = (
        "$errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{AGY_LAUNCHER}', [ref]$null, [ref]$errors); "
        "if ($errors) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )
    done = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_ollama_launcher_ships_raised_wall_time_default() -> None:
    """Dec 8 evidence: 5 of 27 sessions aborted at exactly the 15m wall-time default (exit 55)."""
    text = _ollama_text()
    assert '[string]$MaxWallTime = "60m"' in text, "wall-time default must be raised to 60m (#5098)"
    assert '"15m"' not in text, "the 15m default that aborted lanes must be gone"


def test_ollama_launcher_ships_raised_turn_default() -> None:
    """Turn-cap aborts (exit 53) must not cut half-finished lane work at 60 turns."""
    text = _ollama_text()
    assert "[int]$MaxSessionTurns = 160" in text, "turn default must be raised to 160 (#5098)"
    assert "--max-session-turns $MaxSessionTurns" in text, "the flag must stay param-overridable"
    assert "--max-wall-time '$MaxWallTime'" in text, "the wall-time flag must stay param-overridable"
